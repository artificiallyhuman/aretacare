# AI Configuration Guide

This directory contains configuration files for AretaCare's AI functionality. All OpenAI models and prompts are centralized in `ai_config.py` for easy maintenance.

## Quick Start

**To change which AI model the platform uses:**

Edit `ai_config.py` and update the model constants:

```python
# Main conversational AI model
CHAT_MODEL = "gpt-6.2-sol"  # Any Responses API model; check OpenAI's deprecations page first
CHAT_REASONING_EFFORT = "medium"  # sent on every CHAT_MODEL request
CHAT_SERVICE_TIER = "fast"  # OpenAI's Fast tier (2x the standard price); "" for standard

# Audio transcription model
TRANSCRIPTION_MODEL = "gpt-transcribe"
```

**To modify AI prompts:**

All prompts are in `ai_config.py`. Simply edit the prompt text directly.

## Configuration Structure

### Model Settings

Located at the top of `ai_config.py`:

- `CHAT_MODEL` - Main model for conversations, summaries, coaching, etc.
- `CHAT_REASONING_EFFORT` / `CHAT_SERVICE_TIER` - Sent on every `CHAT_MODEL` request (`openai_service._with_chat_settings`), so a model change can't silently switch to that model's defaults
- `TRANSCRIPTION_MODEL` - Model for audio transcription
- `TALK_MODEL` / `TALK_BACKEND_MODEL` / `TALK_VOICE` - iOS Talk mode: the live voice model, the model it delegates lookups and writes to, and the voice. Prompts: `TALK_INSTRUCTIONS` (voice model), `TALK_BACKEND_INSTRUCTIONS` (delegated model), `TALK_JOURNAL_SYNTHESIS_PROMPT` (journal entries from a finished call). Both instruction prompts embed `TALK_SAFETY_BOUNDARIES`, which a test keeps in step with `SYSTEM_PROMPT`. Calls from CarPlay append `TALK_DRIVING_INSTRUCTIONS` (voice) and `TALK_BACKEND_DRIVING_NOTE` (backend) after everything else; CarPlay's one-tap starts append `TALK_OPENINGS[opening]` (voice); the rules for writing questions for the care team are in `TALK_BACKEND_INSTRUCTIONS` for every call. The client picks these by enum only.

**Note:** All services use the OpenAI Responses API.

### Context Settings

Control how much information is sent to the AI:

- `MAX_CONVERSATION_CONTEXT` - Number of recent conversation messages (default: 15)
- `MAX_SUMMARY_CONTEXT` - Messages for medical summary context (default: 50)
- `MAX_JOURNAL_TOKENS` - Maximum tokens for journal context (default: 50,000)
  - Uses tiered loading: last 7 days full detail, 8-30 days summarized
  - 1 token ≈ 4 characters
- `MAX_RELEVANT_JOURNAL_TOKENS` - Maximum tokens for semantically retrieved journal entries (default: 20,000)

### Core Prompts

#### System Prompt (`SYSTEM_PROMPT`)
The foundational prompt defining AretaCare's role and safety boundaries. Used in most AI interactions.

**When to edit:** To change core behavior, tone, or safety guidelines across the entire platform.

#### Conversation Instructions (`CONVERSATION_INSTRUCTIONS`)
Additional instructions for conversational responses (formatting, length, style).

**When to edit:** To adjust how the AI formats responses in chat.

### Task-Specific Prompts

Each feature has dedicated prompts and functions:

| Feature | Function/Constant | Purpose |
|---------|------------------|---------|
| Jargon Translation | `get_jargon_translation_prompt()` | Explain medical terms |
| Conversation Coaching | `get_conversation_coaching_prompt()` | Help prepare for appointments |
| Document Categorization | `get_document_categorization_prompt()` | Classify uploaded documents using native file support |
| Audio Categorization | `get_audio_categorization_prompt()` | Classify voice recordings |
| Journal Synthesis (Conversation) | `JOURNAL_SYNTHESIS_PROMPT` | Generate journal entries from conversations with date interpretation ("Thursday", "next week") and automatic entry splitting for events on different dates |
| Journal Synthesis (Documents) | `DOCUMENT_JOURNAL_SYNTHESIS_PROMPT` | Generate comprehensive journal entries from uploaded documents using native file support (analyzes actual PDFs/images via presigned URLs for faster, more accurate synthesis) |
| Journal Synthesis (Audio) | `AUDIO_JOURNAL_SYNTHESIS_PROMPT` | Generate comprehensive journal entries from audio transcriptions |
| Daily Digest | `DAILY_PLAN_SYSTEM_PROMPT` | Generate daily care digests |
| Trusted-source search | `TRUSTED_HEALTH_DOMAINS`, `WEB_SEARCH_INSTRUCTIONS`, `TRUSTED_SEARCH_INSTRUCTIONS` | The only sites chat, Talk and the tools can search, and how they use the results |
| Admin Report | `ADMIN_REPORT_SYSTEM_PROMPT` | Analyze security/error/API logs for concerning patterns and generate actionable insights for administrators |

### Categories

Document and audio categories are defined in:
- `DOCUMENT_CATEGORIES` - 12 document types (lab results, imaging reports, etc.)
- `AUDIO_CATEGORIES` - 12 audio types (symptom updates, appointment recaps, etc.)

**When to edit:** To add new categories or change category descriptions.

### Fallback Messages

Default responses when AI calls fail:
- `FALLBACK_JARGON_TRANSLATION` - Translation failure
- `FALLBACK_COACHING` - Coaching failure
- `FALLBACK_CHAT` - Chat failure
- `FALLBACK_DOCUMENT_CATEGORY` - Document categorization failure
- `FALLBACK_AUDIO_CATEGORY` - Audio categorization failure

## Common Modifications

### Change AI Model

```python
# Switch to a different OpenAI model (it must support the Responses API, tools and web search)
CHAT_MODEL = "gpt-6.2-astra"
```

### Modify Safety Guidelines

Edit the `SYSTEM_PROMPT` to change safety boundaries:

```python
SYSTEM_PROMPT = """You are AretaCare...

STRICT SAFETY BOUNDARIES - YOU MUST NEVER:
- [Add or modify safety rules here]
...
"""
```

### Add New Document Category

1. Add to `DOCUMENT_CATEGORIES`:
```python
DOCUMENT_CATEGORIES = {
    # ... existing categories ...
    "new_category": "Description of new category"
}
```

2. Update the corresponding database enum in `backend/app/models/document.py`

### Change Prompt Wording

Find the prompt in `ai_config.py` and edit directly:

```python
def get_jargon_translation_prompt(medical_term: str, context: str = "") -> str:
    """Generate prompt for medical jargon translation"""
    return f"""Please explain the following medical term...

    [Modify instructions here]
    """
```

## Testing Changes

After modifying `ai_config.py`:

1. **Local Development:**
   ```bash
   docker compose restart backend
   ```

2. **Production:**
   - Commit changes to git
   - Push to your deployment platform (e.g., Render)
   - The backend will automatically restart with new settings

## Best Practices

1. **Version Control:** Always commit prompt changes to git with clear descriptions
2. **Test Thoroughly:** Test AI responses after changing prompts or models
3. **Safety First:** Never remove safety boundaries from prompts
4. **Backup:** Keep previous working prompts in comments when making major changes
5. **Document:** Add comments explaining why specific wording is important

## Example: Switching Models

To switch from GPT-6.2 Sol to a different model:

```python
# Before
CHAT_MODEL = "gpt-6.2-sol"

# After
CHAT_MODEL = "gpt-6.2-astra"
```

Before switching, run the same synthetic cases through both models and compare: the safety
boundaries (dose changes, diagnoses, prognosis, interactions, 911 and 988), answer length,
journal entries (no repeats of what the journal already records), JSON validity for the
profile, and latency. That is how gpt-5.6-sol was replaced on Dec 2, 2026.

Restart backend:
```bash
docker compose restart backend
```

Test key features:
- Send a conversation message
- Translate medical jargon
- Generate a daily digest
- Upload a document (test categorization)

## Troubleshooting

**Issue:** Changes not taking effect

**Solution:** Restart the backend service. Python imports are cached.

---

**Issue:** AI responses are too verbose/brief

**Solution:** Modify the relevant prompt to adjust response length and style. Edit prompts in `ai_config.py` to be more specific about desired output format.

---

## Support

For questions or issues:
- Check the main project `README.md`
- Review `docs/SAFETY_GUIDELINES.md` before modifying safety-related prompts
- Open an issue on GitHub
