from functools import cached_property

from flask import g

from udata.api import api
from udata.auth.access import Access, authorizes
from udata.auth.grants import Action, Scope
from udata.core.access_type.constants import (
    AccessAudienceCondition,
    AccessAudienceType,
    AccessType,
    InspireLimitationCategory,
)
from udata.core.access_type.models import AccessAudience
from udata.core.spatial.forms import SpatialCoverageField
from udata.forms import ModelForm, fields, validators
from udata.i18n import lazy_gettext as _
from udata.mongo.errors import FieldValidationError

from .constants import (
    CHECKSUM_TYPES,
    DESCRIPTION_SHORT_SIZE_LIMIT,
    DESCRIPTION_SIZE_LIMIT,
    RESOURCE_FILETYPES,
    RESOURCE_TYPES,
    TITLE_SIZE_LIMIT,
    UpdateFrequency,
)
from .models import (
    HOSTED_RESOURCE_PROTECTED_FIELDS,
    Checksum,
    Dataset,
    License,
    Resource,
    Schema,
    normalize_format,
)

__all__ = ("DatasetForm", "ResourceForm")


class ChecksumForm(ModelForm):
    model_class = Checksum
    type = fields.SelectField(choices=list(CHECKSUM_TYPES), default="sha1")
    value = fields.StringField(_("Checksum value"), [validators.DataRequired()])


class SchemaForm(ModelForm):
    model_class = Schema
    url = fields.URLField(_("URL of the schema"))
    name = fields.StringField(_("Name of the schema"))
    version = fields.StringField(_("Version of the schema"))

    def validate(self, extra_validators=None):
        validation = super().validate(extra_validators)

        try:
            Schema(url=self.url.data, name=self.name.data, version=self.version.data).clean(
                check_schema_in_catalog=True
            )
        except FieldValidationError as err:
            field = getattr(self, err.field)
            field.errors.append(str(err))
            return False

        return validation


class DatasetExtrasField(fields.ExtrasField):
    @cached_property
    def reserved_access(self):
        # Both parsing and saving must use the producer from before the update.
        form = self._form
        if form.model_class is Resource:
            # A nested resource inherits the scope of the dataset being edited.
            form = form._parent_form
        if form and form.instance is not None:
            obj = form.instance
        else:
            obj = (form.organization.data if form else None) or Scope.PLATFORM
        return {
            pattern for pattern, action in self.extras.reserved.items() if Access(obj, action).can()
        }

    def can_write_reserved(self, pattern):
        return pattern in self.reserved_access


class BaseResourceForm(ModelForm):
    title = fields.StringField(
        _("Title"), [validators.DataRequired(), validators.Length(max=TITLE_SIZE_LIMIT)]
    )
    description = fields.MarkdownField(
        _("Description"), [validators.Length(max=DESCRIPTION_SIZE_LIMIT)]
    )
    filetype = fields.RadioField(
        _("File type"),
        [validators.DataRequired()],
        choices=list(RESOURCE_FILETYPES),
        description=_("Whether the resource is an uploaded file, a remote file or an API"),
    )
    type = fields.RadioField(
        _("Type"),
        [validators.DataRequired()],
        choices=list(RESOURCE_TYPES),
        default="other",
        description=_("Resource type (documentation, API...)"),
    )
    url = fields.URLField(_("URL"), [validators.DataRequired()])
    format = fields.StringField(
        _("Format"),
        filters=[normalize_format],
    )
    checksum = fields.FormField(ChecksumForm)
    mime = fields.StringField(
        _("Mime type"),
        description=_("The mime type associated to the extension. (ex: text/plain)"),
    )
    filesize = fields.IntegerField(
        _("Size"), [validators.optional()], description=_("The file size in bytes")
    )
    extras = DatasetExtrasField()
    schema = fields.FormField(SchemaForm)

    def validate_filetype(self, field):
        # Only an upload makes a hosted file, and uploads never go through this
        # form: they build the resource or set the filetype themselves. Only the
        # resources nested in a dataset payload do, so a resource created here is a
        # link (the resource endpoints apply the same rules through `patch()`).
        if self._obj is None:
            if field.data != "remote":
                raise validators.ValidationError(
                    _("Only remote resources can be created without an upload")
                )
        elif field.data != self._obj.filetype:
            raise validators.ValidationError(
                _("Cannot modify %(field)s after creation", field="filetype")
            )

    def populate_obj(self, obj):
        # The protected fields are skipped rather than written then restored: mongoengine
        # keeps a field marked as changed once written, and those marks are what the
        # activity records.
        protect = obj.has_hosted_file
        for name, field in self._fields.items():
            if protect and name in HOSTED_RESOURCE_PROTECTED_FIELDS:
                continue
            field.populate_obj(obj, name)


class ResourceForm(BaseResourceForm):
    model_class = Resource

    id = fields.UUIDField()


def unmarshal_frequency(form, field):
    if field.data is None:
        return
    # We don't need to worry about invalid field.data being fed to UpdateFrequency here,
    # since the API will already have ensured incoming data matches the field definition,
    # which in our case is an enum of valid UpdateFrequency values.
    field.data = UpdateFrequency(field.data)


class AccessAudienceForm(ModelForm):
    model_class = AccessAudience

    role = fields.SelectField(choices=[e.value for e in AccessAudienceType])
    condition = fields.SelectField(choices=[e.value for e in AccessAudienceCondition])


class DatasetOwnerField(fields.CurrentUserField):
    def pre_validate(self, form):
        if form.instance and self.data == form.instance.owner:
            return
        if not form.instance and (key := getattr(g, "scoped_key", None)):
            if self.data and self.data != key.user:
                raise validators.ValidationError(_("You can only set yourself as owner"))
            self.data = key.user
            return
        super().pre_validate(form)


class DatasetOrganizationField(fields.PublishAsField):
    def pre_validate(self, form):
        if form.instance and self.data == form.instance.organization:
            return
        if not form.instance:
            key = getattr(g, "scoped_key", None)
            if key and key.organization and not self.data:
                self.data = key.organization
            if self.data and authorizes(g.identity, Action.CREATE_DATASET, self.data.id):
                form.owner.data = None
                return
            if key and self.data:
                api.abort(
                    403, f"API key requires {Action.CREATE_DATASET} on organization:{self.data.id}"
                )
        super().pre_validate(form)


class DatasetForm(ModelForm):
    model_class = Dataset

    title = fields.StringField(
        _("Title"), [validators.DataRequired(), validators.Length(max=TITLE_SIZE_LIMIT)]
    )
    acronym = fields.StringField(_("Acronym"), description=_("An optional acronym"))
    description = fields.MarkdownField(
        _("Description"),
        [validators.DataRequired(), validators.Length(max=DESCRIPTION_SIZE_LIMIT)],
        description=_("The details about the dataset (collection process, specifics...)."),
    )
    description_short = fields.StringField(
        _("Short description"),
        [validators.Length(max=DESCRIPTION_SHORT_SIZE_LIMIT)],
        description=_("A short description of the dataset."),
    )
    license = fields.ModelSelectField(_("License"), model=License, allow_blank=True)
    access_type = fields.SelectField(
        choices=[e.value for e in AccessType],
        default=AccessType.OPEN,
        validators=[validators.optional()],
    )
    access_audiences = fields.NestedModelList(AccessAudienceForm)
    authorization_request_url = fields.StringField(_("Authorization request URL"))
    access_type_reason_category = fields.SelectField(
        _("Access type reason category"),
        choices=[e.value for e in InspireLimitationCategory],
        validators=[validators.optional()],
    )
    access_type_reason = fields.StringField(_("Access type reason"))
    frequency = fields.SelectField(
        _("Update frequency"),
        choices=list(UpdateFrequency),
        default=UpdateFrequency.UNKNOWN,
        validators=[validators.optional()],
        # Unmarshaling should not happen during validation, but flask-restx makes it cumbersome
        # to do it earlier, requiring a request parser (unmarshaler) separate from the marshaler,
        # meaning we can't use the same object for @api.expect and @api.marshal_with.
        # This should get better once flask-restx moves to something like marshmallow, which
        # handles marshaling/unmarshaling more symmetrically and in the same object.
        preprocessors=[unmarshal_frequency],
        description=_("The frequency at which data are updated."),
    )
    frequency_date = fields.DateTimeField(_("Expected frequency date"))
    deleted = fields.DateTimeField()
    archived = fields.DateTimeField()
    temporal_coverage = fields.DateRangeField(
        _("Temporal coverage"), description=_("The period covered by the data")
    )
    spatial = SpatialCoverageField(
        _("Spatial coverage"), description=_("The geographical area covered by the data.")
    )
    tags = fields.TagField(_("Tags"), description=_("Some taxonomy keywords"))
    private = fields.BooleanField(
        _("Private"),
        description=_("Restrict the dataset visibility to you or your organization only."),
    )

    owner = DatasetOwnerField()
    organization = DatasetOrganizationField(_("Publish as"))
    extras = DatasetExtrasField()
    resources = fields.NestedModelList(ResourceForm)
    contact_points = fields.ContactPointListField()
