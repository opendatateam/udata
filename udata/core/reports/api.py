from datetime import UTC, datetime

from flask import request
from flask_login import current_user

from udata.api import API, api, fields
from udata.api_fields import patch
from udata.auth import admin_permission

from .constants import reports_reasons_translations
from .models import Report

ns = api.namespace("reports", "User reported objects related operations (beta)")


@ns.route("/", endpoint="reports")
class ReportsAPI(API):
    @api.doc("list_reports")
    @api.expect(Report.__index_parser__)
    @api.marshal_with(Report.__page_fields__)
    @api.secure(admin_permission)
    def get(self):
        query = Report.objects

        return Report.apply_pagination(Report.apply_sort_filters(query))

    @api.doc("create_report", responses={400: "Validation error"})
    @api.expect(Report.__write_fields__)
    @api.marshal_with(Report.__read_fields__, code=201)
    def post(self):
        report = patch(Report(), request)
        if current_user.is_authenticated:
            report.by = current_user._get_current_object()

        report.save()
        return report, 201


@ns.route("/<report:report>/", endpoint="report")
class ReportAPI(API):
    @api.doc("get_report")
    @api.marshal_with(Report.__read_fields__)
    @api.secure(admin_permission)
    def get(self, report):
        return report

    @api.doc("update_report", responses={400: "Validation error"})
    @api.secure(admin_permission)
    @api.expect(Report.__write_fields__)
    @api.marshal_with(Report.__read_fields__, code=200)
    def patch(self, report):
        report = patch(report, request)
        report.save()
        return report, 200


@ns.route("/<report:report>/dismiss/", endpoint="dismiss_report")
class DismissReportAPI(API):
    @api.doc("dismiss_report")
    @api.secure(admin_permission)
    @api.marshal_with(Report.__read_fields__)
    def post(self, report):
        """Mark a report as handled without action on its subject"""
        if report.dismissed_at:
            return report

        report.dismissed_at = datetime.now(UTC)
        report.dismissed_by = current_user._get_current_object()
        # The callbacks are the actions spam detection held back (notifications…): dismissing
        # the report means the subject is not a spam, so they are run now.
        callbacks = report.callbacks
        report.callbacks = {}
        report.save()

        if callbacks:
            subject = report.subject.fetch()
            for method_name, call_info in callbacks.items():
                method = getattr(subject, method_name, None)
                if method:
                    method(*call_info.get("args", []), **call_info.get("kwargs", {}))
        return report


@ns.route("/reasons/", endpoint="reports_reasons")
class ReportsReasonsAPI(API):
    @api.doc("list_reports_reasons")
    @ns.response(200, "list of available reasons associated with their labels", fields.Raw)
    def get(self):
        return reports_reasons_translations()
