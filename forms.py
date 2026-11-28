"""Validated, CSRF-protected forms."""
import re

from flask_wtf import FlaskForm
from wtforms import (BooleanField, DateTimeLocalField, IntegerField, PasswordField, SelectField, StringField,
                     SubmitField, TextAreaField, URLField)
from wtforms.validators import URL, DataRequired, Length, NumberRange, Optional, Regexp, ValidationError

SLUG_RE = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"


def http_url(form, field):
    if field.data and not re.match(r"^https?://", field.data.strip(), re.I):
        raise ValidationError("Use a full http:// or https:// address.")


class LoginForm(FlaskForm):
    username = StringField("Username", validators=[DataRequired(), Length(max=120)])
    password = PasswordField("Password", validators=[DataRequired(), Length(max=256)])
    submit = SubmitField("Sign in")


class ActionForm(FlaskForm):
    """Empty form used only for its CSRF token on POST buttons."""
    submit = SubmitField("Submit")


class ArticleForm(FlaskForm):
    title = StringField("Headline", validators=[DataRequired(), Length(min=5, max=500)])
    description = TextAreaField("Summary", validators=[Optional(), Length(max=2000)],
                                description="Short summary shown on cards and at the top of the story.")
    content = TextAreaField("Story text", validators=[Optional(), Length(max=100_000)],
                            description="Only for stories written by your newsroom. Separate paragraphs with a blank line. Plain text only.")
    category = SelectField("Category", validators=[DataRequired()])
    video_url = StringField("Video link (Instagram, YouTube, TikTok or Facebook)",
                            validators=[Optional(), Length(max=2000)],
                            description="Paste the post or Reel link, e.g. https://www.instagram.com/reel/ABC123xyz/. "
                                        "The video is embedded with the platform's own player and credits the creator.")
    image_url = URLField("Image URL", validators=[Optional(), URL(require_tld=True), http_url, Length(max=2000)])
    author = StringField("Author / byline", validators=[Optional(), Length(max=200)])
    source = StringField("Source / publisher", validators=[DataRequired(), Length(max=120)])
    source_url = URLField("Original story URL", validators=[Optional(), URL(require_tld=True), http_url, Length(max=2000)],
                          description="Required for stories from other publishers. Leave blank for your own reporting.")
    published_at = DateTimeLocalField("Published (Phnom Penh time)", format="%Y-%m-%dT%H:%M", validators=[Optional()])
    is_published = BooleanField("Published", default=True)
    is_featured = BooleanField("Featured on the homepage")
    is_breaking = BooleanField("Breaking news (shown in the ticker for 24h)")
    submit = SubmitField("Save story")


    # Set by the edit view for stories imported from a feed/API (their source_url is the publisher's article).
    imported = False

    def validate_video_url(self, field):
        from services.video import PROVIDERS, parse_video

        if field.data and not parse_video(field.data):
            raise ValidationError(f"This isn't a supported video link. Paste a public {PROVIDERS} post or video link.")

    def validate_image_url(self, field):
        from services.video import is_social_link

        if field.data and is_social_link(field.data):
            raise ValidationError("This is a link to a post or video page, not an image. Put video links in "
                                  "“Video link”, and use a direct image address here (usually ending in .jpg, .png or .webp).")

    def validate_source_url(self, field):
        from services.video import is_social_link

        if self.imported and field.data and is_social_link(field.data):
            raise ValidationError("For imported stories this must stay the link to the publisher's original article, "
                                  "so readers can read the full story there. Put video links in “Video link”.")


class CategoryForm(FlaskForm):
    name = StringField("Name", validators=[DataRequired(), Length(max=120)])
    slug = StringField("URL slug", validators=[Optional(), Length(max=80), Regexp(SLUG_RE, message="Lowercase letters, numbers and hyphens only.")])
    description = StringField("Description", validators=[Optional(), Length(max=300)])
    sort_order = IntegerField("Sort order", default=100, validators=[Optional(), NumberRange(0, 10000)])
    show_in_nav = BooleanField("Show in navigation", default=True)
    show_on_home = BooleanField("Show a section on the homepage", default=True)
    submit = SubmitField("Save category")


class CategoryDeleteForm(FlaskForm):
    move_to = SelectField("Move its stories to", validators=[DataRequired()])
    submit = SubmitField("Delete category")


class SourceForm(FlaskForm):
    name = StringField("Display name", validators=[DataRequired(), Length(max=160)])
    publisher = StringField("Publisher (shown as the source)", validators=[DataRequired(), Length(max=120)])
    provider = SelectField("Type", choices=[("rss", "RSS / Atom feed"), ("guardian", "The Guardian Open Platform API"),
                                            ("newsapi", "NewsAPI.org API")])
    url = URLField("Feed or API endpoint URL", validators=[DataRequired(), URL(require_tld=True), http_url, Length(max=2000)])
    category = SelectField("Default category", validators=[DataRequired()])
    auto_categorize = BooleanField("Auto-categorize general stories by keywords", default=True)
    api_key_env = StringField("API key environment variable", validators=[Optional(), Length(max=80), Regexp(r"^[A-Z][A-Z0-9_]*$", message="Use an environment variable name such as GUARDIAN_API_KEY.")],
                              description="API sources only. The key itself stays in the server environment, never in the database.")
    max_items = IntegerField("Max stories per fetch", default=30, validators=[NumberRange(1, 100)])
    enabled = BooleanField("Enabled", default=True)
    notes = TextAreaField("Notes (terms of use, attribution requirements)", validators=[Optional(), Length(max=2000)])
    submit = SubmitField("Save source")

    def validate(self, extra_validators=None):
        valid = super().validate(extra_validators)
        if self.provider.data != "rss" and not (self.api_key_env.data or "").strip():
            self.api_key_env.errors = list(self.api_key_env.errors) + [
                "API sources need the name of the environment variable that holds the key."]
            valid = False
        return valid


class SyncSettingsForm(FlaskForm):
    auto_sync_enabled = BooleanField("Automatic updates enabled")
    sync_interval_minutes = IntegerField("Check for new stories every (minutes)", validators=[DataRequired(), NumberRange(5, 120)])
    image_lookup_enabled = BooleanField("Look up missing images on the original article page (og:image)")
    submit = SubmitField("Save settings")
