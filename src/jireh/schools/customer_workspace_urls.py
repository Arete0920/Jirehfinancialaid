"""Explicit customer acceptance allowlist; never production routing."""
from django.urls import path

from jireh.financial_aid.family_views import family_annual_draft
from jireh.financial_aid.student_views import remove_student, select_student, select_students
from .customer_workspace import (
    acceptance_only, workspace_case, workspace_case_offer, workspace_case_projection, workspace_income_evidence,
    workspace_director, workspace_family, workspace_home, workspace_need_decision,
)
from .workspace_questionnaire import workspace_questionnaire
from .workspace_review import workspace_rehearsal_receipt, workspace_review
from .workspace_contributor_exception import workspace_contributor_decision, workspace_contributor_exception
from .workspace_documents import (
    workspace_documents, workspace_document_sample, workspace_document_upload,
    workspace_document_read, workspace_document_remove,
)
from .session_views import test_family_login, test_family_logout

FAMILY = "workspace/family/<uuid:school_id>/<uuid:household_id>/<uuid:academic_year_id>/"
DIRECTOR = "workspace/director/<uuid:school_id>/<uuid:academic_year_id>/"

urlpatterns = [
    path("workspace/", acceptance_only(workspace_home), name="jireh_workspace"),
    path("workspace/sign-in/", acceptance_only(test_family_login), name="jireh_workspace_login"),
    path("workspace/sign-out/", acceptance_only(test_family_logout), name="jireh_workspace_logout"),
    path(FAMILY, acceptance_only(workspace_family), name="jireh_workspace_family"),
    path(FAMILY + "draft/", acceptance_only(family_annual_draft), name="jireh_workspace_draft"),
    path(FAMILY + "students/include/", acceptance_only(select_students), name="jireh_workspace_select_batch"),
    path(FAMILY + "students/<uuid:student_id>/", acceptance_only(select_student),
         name="jireh_workspace_select"),
    path(FAMILY + "students/<uuid:student_id>/reselect/<uuid:after_selection_id>/",
         acceptance_only(select_student), name="jireh_workspace_reselect"),
    path(FAMILY + "selections/<uuid:selection_id>/remove/", acceptance_only(remove_student),
         name="jireh_workspace_remove"),
    path(FAMILY + "questionnaire/", acceptance_only(workspace_questionnaire),
         name="jireh_workspace_questionnaire"),
    path(FAMILY + "documents/", acceptance_only(workspace_documents), name="jireh_workspace_documents"),
    path(FAMILY + "documents/sample/<slug:variant>/", acceptance_only(workspace_document_sample),
         name="jireh_workspace_document_sample"),
    path(FAMILY + "documents/upload/", acceptance_only(workspace_document_upload),
         name="jireh_workspace_document_upload"),
    path(FAMILY + "documents/<uuid:document_id>/read/", acceptance_only(workspace_document_read),
         name="jireh_workspace_document_read"),
    path(FAMILY + "documents/<uuid:document_id>/remove/", acceptance_only(workspace_document_remove),
         name="jireh_workspace_document_remove"),
    path(FAMILY + "review/", acceptance_only(workspace_review), name="jireh_workspace_review"),
    path(FAMILY + "review/rehearsal-receipt/", acceptance_only(workspace_rehearsal_receipt),
         name="jireh_workspace_rehearsal_receipt"),
    path(FAMILY + "review/contributor-exception/", acceptance_only(workspace_contributor_exception),
         name="jireh_workspace_contributor_exception"),
    path(DIRECTOR, acceptance_only(workspace_director), name="jireh_workspace_director"),
    path(DIRECTOR + "cases/<uuid:application_id>/", acceptance_only(workspace_case),
         name="jireh_workspace_case"),
    path(DIRECTOR + "cases/<uuid:application_id>/income-evidence/",
         acceptance_only(workspace_income_evidence), name="jireh_workspace_income_evidence"),
    path(DIRECTOR + "cases/<uuid:application_id>/need-decision/",
         acceptance_only(workspace_need_decision), name="jireh_workspace_need_decision"),
    path(DIRECTOR + "cases/<uuid:application_id>/need-projection/",
         acceptance_only(workspace_case_projection), name="jireh_workspace_case_projection"),
    path(DIRECTOR + "cases/<uuid:application_id>/contributor-decision/",
         acceptance_only(workspace_contributor_decision), name="jireh_workspace_contributor_decision"),
    path(DIRECTOR + "cases/<uuid:application_id>/fictional-offer/<uuid:student_id>/",
         acceptance_only(workspace_case_offer), name="jireh_workspace_case_offer"),
]
