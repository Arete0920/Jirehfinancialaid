"""Diagnostic axe-core survey of the existing disposable loopback demonstration."""
import argparse
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tarfile
from urllib.parse import urlsplit
from urllib.request import urlopen

from verify_local_browser_demo import BASE, ROOT, wait_for_demo

VERSION = "4.14.1"
EXPECTED_INTEGRITY = "sha512-FHfa+lmNjQZfJz1q8wKqIDwC6DExcHt/pkjNQb09a3NPjCKg2rhu5qb2S4r76ASyFNNtuFooJpZe37OgudVGtQ=="
EXPECTED_SCRIPT_SHA256 = "29348999450cdf2849a8e70b7912fc2da85a849da39c0d0d5394f51d4a9ed95c"
REGISTRY = "https://registry.npmjs.org/axe-core"
TARBALL = REGISTRY + "/-/axe-core-" + VERSION + ".tgz"
LIMIT = 16 * 1024 * 1024
TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]


def fetch(url):
    with urlopen(url, timeout=60) as response:
        if response.geturl() != url:
            raise RuntimeError("Unexpected registry redirect")
        value = response.read(LIMIT + 1)
    if len(value) > LIMIT:
        raise RuntimeError("Registry response exceeds bounds")
    return value


def acquire():
    meta = json.loads(fetch(REGISTRY + "/" + VERSION))
    assert (meta["name"], meta["version"]) == ("axe-core", VERSION)
    dist = meta["dist"]
    assert dist["tarball"] == TARBALL
    assert re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", dist["integrity"])
    assert dist["integrity"] == EXPECTED_INTEGRITY, "Previously verified scanner distribution changed"
    raw = fetch(TARBALL)
    assert hashlib.sha512(raw).digest() == base64.b64decode(dist["integrity"][7:], validate=True)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        matches = [m for m in archive if m.name == "package/axe.min.js"]
        assert len(matches) == 1 and matches[0].isfile() and matches[0].size <= LIMIT
        with archive.extractfile(matches[0]) as stream:
            script = stream.read(LIMIT + 1)
        assert len(script) == matches[0].size
    assert hashlib.sha256(script).hexdigest() == EXPECTED_SCRIPT_SHA256
    return script.decode("utf-8"), {
        "version": VERSION, "registry_integrity": dist["integrity"],
        "script_sha256": hashlib.sha256(script).hexdigest(),
        "integrity_scope": "exact release and registry integrity pinned to verified prior evidence artifact"
    }


def local_only(route):
    parsed = urlsplit(route.request.url)
    if parsed.scheme == "http" and parsed.netloc == "127.0.0.1:8765":
        route.continue_()
    else:
        route.abort()


def scan(page, source, label, results, *, diagnostic=False):
    assert page.url.startswith(BASE + "/")
    for width in (1280, 390):
        page.set_viewport_size({"width": width, "height": 900})
        if page.evaluate("typeof window.axe === 'undefined'"):
            page.evaluate(source)
        assert page.evaluate("window.axe.version") == VERSION
        data = page.evaluate("""async ({tags, diagnostic}) => {
          const r = await window.axe.run(document, {runOnly: {type: 'tag', values: tags}});
          const compact = rules => rules.map(x => ({
              rule: x.id, impact: x.impact, affected_nodes: x.nodes.length
          }));
          const details = diagnostic ? r.violations.flatMap(rule => rule.nodes.map(node => ({
              rule: rule.id,
              target: node.target,
              checks: [...node.any, ...node.all, ...node.none].map(check => ({
                  id: check.id,
                  foreground: check.data?.fgColor ?? null,
                  background: check.data?.bgColor ?? null,
                  contrast_ratio: check.data?.contrastRatio ?? null,
                  expected_ratio: check.data?.expectedContrastRatio ?? null
              }))
          }))) : [];
          return {passes: r.passes.length, violations: compact(r.violations),
                  manual_review: compact(r.incomplete), inapplicable: r.inapplicable.length,
                  contrast_details: details};
        }""", {"tags": TAGS, "diagnostic": diagnostic})
        assert data["passes"] or data["violations"], "No applicable rules evaluated"
        results.append({"state": label, "width": width, **data})
        print(json.dumps({"state": label, "width": width,
                          "violations": len(data["violations"]),
                          "manual_review": len(data["manual_review"])}), flush=True)
    page.set_viewport_size({"width": 1280, "height": 900})


def survey(source, results, *, presenter_only=False):
    from playwright.sync_api import sync_playwright, expect
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 8765))
    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts/run_local_browser_demo.py")], cwd=ROOT)
    try:
        wait_for_demo(proc)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1280, "height": 900}, service_workers="block")
            context.route("**/*", local_only)
            page = context.new_page()
            page.set_default_timeout(15000)

            def audit(label):
                scan(page, source, label, results)

            def sign_in(persona, link):
                response = page.goto(BASE + "/local-demo/")
                assert response is not None and response.status == 200
                page.get_by_role("button", name=persona, exact=True).click()
                expect(page.locator("#authstatus")).to_have_text("Synthetic session active")
                page.get_by_role("link", name=link).click()

            response = page.goto(BASE + "/local-demo/")
            assert response is not None and response.status == 200
            scan(page, source, "presenter-guide", results, diagnostic=True)
            if presenter_only:
                context.close()
                browser.close()
                return
            response = page.goto(BASE + "/workspace/")
            assert response is not None and response.status == 200
            expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
            audit("sign-in")
            sign_in("Family applicant", "Open family financial workspace")
            expect(page.get_by_role("heading", name="Family applications")).to_be_visible()
            audit("family-workspace")
            page.get_by_role("link", name=re.compile("Sample Family")).click()
            expect(page.locator("#draft-state")).to_have_text("No draft exists for this year.")
            page.get_by_role("button", name="Create annual draft").click()
            expect(page.locator("#draft-state")).to_have_text("DRAFT — saved")
            audit("student-selection")
            page.get_by_role("checkbox", name="Select all available students").check()
            page.get_by_role("button", name="Save selected students", exact=True).click()
            expect(page.locator("#selected-count")).to_have_text("2 selected")
            page.get_by_role("link", name="Open financial questionnaire").click()
            expect(page.locator("#questionnaire-detailed-mode")).to_have_attribute("aria-pressed", "true")
            audit("questionnaire-entry")
            page.locator('[data-questionnaire-go="profile_circumstances"]').click()
            for field, value in (("has_properties", "NO"), ("has_vehicles", "YES"),
                                 ("has_education_costs", "YES"), ("has_businesses", "YES"),
                                 ("income_changed", "NO"), ("sources_distinct", "YES")):
                page.locator(f"#id_profile_circumstances-{field}").select_option(value)
            audit("circumstances")
            for section, field in (("income", "wages"), ("businesses", "0-reference"),
                                   ("assets", "checking"), ("debts", "credit_cards"),
                                   ("housing", "tenure"), ("vehicles", "0-ownership"),
                                   ("expenses", "electricity"), ("education", "0-dependent_label")):
                page.locator(f'[data-questionnaire-go="profile_{section}"]').click()
                expect(page.locator(f"#id_profile_{section}-{field}")).to_be_visible()
                if section == "housing":
                    page.locator("#id_profile_housing-tenure").select_option("RENT")
                    expect(page.locator("#id_profile_housing-rent_monthly")).to_be_visible()
                if section == "vehicles":
                    page.locator("#id_profile_vehicles-0-ownership").select_option("FINANCED")
                audit("questionnaire-" + section)
            page.get_by_role("link", name="Return to annual application").click()
            page.get_by_role("link", name="Manage supporting documents").click()
            expect(page.locator("#document-count")).to_have_text("0 listed")
            audit("documents")
            page.get_by_role("link", name="Return to annual application").click()
            page.get_by_role("link", name="Review fictional application").click()
            expect(page.locator("#submission-state")).to_have_text("Application state: DRAFT")
            audit("unpaid-review")
            page.get_by_role("button", name="Sign out").click()
            expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
            sign_in("School A director", "Open director financial workspace")
            page.get_by_role("link", name=re.compile("Synthetic Christian Academy")).click()
            expect(page.locator("#draft-total")).to_have_text("1")
            audit("director-workload")
            page.get_by_role("link", name="Open case").click()
            expect(page.locator("#case-child-count")).to_have_text("2")
            audit("director-case")
            context.close()
            browser.close()
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--presenter-only", action="store_true",
                        help="Investigate the initial static fictional presenter screen only.")
    args = parser.parse_args()
    source, provenance = acquire()
    results = []
    complete = False
    try:
        survey(source, results, presenter_only=args.presenter_only)
        complete = True
    finally:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps({
            "scanner": provenance, "tags": TAGS, "complete": complete,
            "scanned_state_viewport_pairs": len(results), "results": results,
            "violation_rule_occurrences": sum(len(x["violations"]) for x in results),
            "manual_review_rule_occurrences": sum(len(x["manual_review"]) for x in results),
            "scope": "fictional loopback demo; no live data or paid submission",
            "presenter_only": args.presenter_only,
            "accessibility_conformance_established": False,
            "commercial_release_authorized": False
        }, indent=2) + "\n")


if __name__ == "__main__":
    main()
