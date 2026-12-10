# Localization (backend)

- Identifiers, enums, statuses and all numeric/financial fields are language-independent and never translated.
- `AgentConstraints.language` (`en` | `si` | `ta`, optional) is sent with recommendation requests. When it is omitted, the farmer profile's `preferred_language` is used. The language is stored in the run's constraints, so monitoring re-runs keep it.
- Explanations (`app/agents/explanations.py`): the reasoner may only choose from the four allowlisted English sentences. Each sentence has a fixed Sinhala and Tamil translation, and none of them contain numbers. Responses add `explanation_language` and `explanation_en` (the English original) to `recommendation`. If any translation is missing, the whole explanation falls back to English and a warning is added. Financial values are separate structured fields and are identical across languages.
- `PUT /api/v1/farmer/profile/language` `{preferred_language}` changes only the language (404 without a profile, 422 for unsupported values).
- No migration: `farmer_profiles.preferred_language` already exists, and the run language lives in the JSON constraints.
- Not localized: notification titles and messages, tool summaries, warnings and missing-input questions are generated in English. Translations were written by the developer and need review by native speakers.
