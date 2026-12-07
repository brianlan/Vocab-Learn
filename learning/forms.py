from django import forms
from .authoring import LANGUAGE_PAIRS, validate_source
from .models import Deck


class LearnerPreferencesForm(forms.Form):
    selection_add_enabled = forms.BooleanField(required=False, label="Enable selection add")
    autoplay_enabled = forms.BooleanField(required=False, label="Autoplay sentence audio")
    language_pair = forms.ChoiceField(label="Default language pair", choices=[
        (f"{target}:{native}", f"{target} → {native}") for target, native in sorted(LANGUAGE_PAIRS)
    ])


class DeckForm(forms.ModelForm):
    class Meta:
        model = Deck
        fields = ["name", "description"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}


class CardForm(forms.Form):
    word = forms.CharField(required=False, strip=False)
    explanation = forms.CharField(strip=False, widget=forms.Textarea(attrs={"rows": 5}))
    target_language = forms.ChoiceField(required=False, choices=[("English", "English"), ("Spanish", "Spanish")])
    native_language = forms.ChoiceField(required=False, choices=[("Chinese", "Chinese"), ("Spanish", "Spanish")])

    def __init__(self, *args, source_identity=None, target_language="", native_language="", **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["explanation"].required = False
        self.fields["explanation"].help_text = "Optional. Leave blank for an AI-generated learner definition. Missing pronunciation and synonyms are also prepared automatically."
        if target_language:
            self.fields["target_language"].initial = target_language
        if native_language:
            self.fields["native_language"].initial = native_language
        if source_identity is not None:
            self.fields["source_identity"] = forms.CharField(widget=forms.HiddenInput, initial=source_identity,
                                                            required=False, max_length=64)

    def clean(self):
        cleaned = super().clean()
        source = validate_source("vocabulary", cleaned)
        if "source_identity" in self.fields:
            if not cleaned.get("source_identity"):
                raise forms.ValidationError("This edit form is out of date. Reload the page before saving.")
            source["source_identity"] = cleaned["source_identity"]
        return source


class ImportForm(forms.Form):
    file = forms.FileField(help_text="UTF-8 CSV, up to 5 MB and 10,000 records. The entire batch is validated before saving.")
