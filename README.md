# AretaCare

**Calm | Clarity | Confidence**

A secure platform for patients and caregivers to organize information, understand complex concepts, and prepare for clearer conversations with care teams.

Available as a **free web app** and a **native iOS app** (subscription with a 7-day free trial).

---

## The Problem

When someone you love is facing a health challenge, information comes at you from everywhere. Doctors explain things during rounds. Nurses relay instructions. Specialists share pieces of the puzzle. Reports arrive full of unfamiliar terms.

AretaCare was built from this experience—sitting beside a loved one, trying to keep track of everything while feeling overwhelmed.

---

## What It Does

### Core Experience

**Conversation** — Talk to AretaCare like you would a knowledgeable friend. Ask questions, share updates, upload documents, or record voice notes. It remembers your care situation and helps you make sense of complex medical information. For general health questions it can search a fixed list of trusted health sites (MedlinePlus, the CDC, the FDA, Mayo Clinic, and others) and link the pages it used.

**Talk** (iOS app) — Have a spoken conversation instead of typing. The assistant knows your care session, can look things up, and can add journal entries or suggest Health Profile updates when you ask — reading each change back before it is saved. Every conversation is recorded, transcribed, and saved to Audio Recordings.

**CarPlay** (iOS 26.4 or later) — Talk in the car, by voice only. The same screen also appears on Apple HomeView at home (iOS 27.3 or later). It offers three one-tap starts: Talk, Catch me up (a short spoken recap of the day) and Share an update (a visit, a medication change, a new symptom, saved through the usual read-back), and shows the care session and who it's shared with, where you can switch care sessions. Answers are spoken and never shown on the screen, and a Talk conversation already running on the iPhone carries on in the car. **Use in CarPlay & HomeView** (Settings → Security, on by default) turns AretaCare off in both.

**Journal** — Every conversation automatically becomes a searchable timeline. Appointments, test results, care decisions, and milestones are captured and organized by date—no manual logging required. When you ask about past events, semantic search finds the most relevant entries from your full history.

**Daily Digest** — Each day, get a summary of what's happening: recent changes, upcoming reminders, and suggested questions for your care team. Fully editable if you want to add your own notes.

**Health Profile** — A shareable summary you can take to providers, caregivers, or family helping with care. Covers patient details, caregivers, providers, conditions, medications, allergies, and key events. You review and approve all changes before they're saved, and suggested changes never repeat what the profile already has or what's already waiting for review. Shared copies (PDF or clipboard) carry a built-in disclaimer.

### Organization

**Multiple Care Sessions** — Managing care for different people, or want to keep situations separate? Create up to 5 care sessions, each with its own conversations, documents, journal, and profile. When you have multiple care sessions, each gets a distinct background color so you always know which one you're in. Deleting a care session shows what will be deleted and who it's shared with, and asks you to type its name.

**Care Session Sharing** — Invite up to 9 other people to collaborate on a care session. Everyone sees the same information and can contribute to conversations. The chat's title shows who can see the care session ("You, Sarah & Tom"); tap it to manage collaborators. At login, a reminder popup alerts you when your current care session has collaborators.

**Documents & Audio** — Upload PDFs, images, and text files (up to 30MB). Record audio directly in the app. Everything is automatically categorized and transcribed so you can find it later. Scanned PDFs are processed with OCR to extract text. Duplicate filenames are detected before upload with an option to proceed or cancel. Multi-part documents (e.g., a long report split across several PDFs) are automatically detected and cross-referenced in the journal.

### Tools (Free — No Account Required)

**Jargon Translator** — Paste confusing medical language and get clear explanations in plain terms, with links to pages found on trusted health sites (such as MedlinePlus, Mayo Clinic, Cleveland Clinic, and the CDC).

**Conversation Coach** — Preparing for an appointment? Get help forming the right questions to ask your care team, with links to relevant medical resources. Sign in to use voice input and get personalized results from your journal.

### Security

**Multi-Factor Authentication** — Optional extra protection with passkeys, authenticator apps, or backup codes. Trusted devices skip MFA on recognized browsers.

**Controlled Access** — New signups require an invitation from an administrator, keeping the platform secure and manageable.

### Accessibility

AretaCare is built to work for everyone. Full **VoiceOver**, **Voice Control**, and **Switch Control** support across both web and iOS. **Dynamic Type** scales body content (messages, journal entries, profile cards) through all 12 sizes; navigation chrome adapts gracefully at the largest sizes. **Reduce Motion** is respected by loading skeletons, typing indicators, and banner transitions. Disabled controls meet **WCAG AA contrast**.

---

## Safety Boundaries

AretaCare is an organizational tool, not a clinician. It **never**:
- Diagnoses conditions or predicts outcomes
- Recommends or adjusts medications
- Disputes care team decisions
- Gives medical instructions

It always defers to healthcare professionals.

---

## Quick Start

### Prerequisites
- Docker Desktop
- OpenAI API key
- AWS S3 bucket

### Setup
```bash
git clone <repository-url>
cd aretacare
cp backend/.env.example backend/.env
```

Edit `backend/.env`:
```env
OPENAI_API_KEY=sk-your-key
AWS_ACCESS_KEY_ID=your-key
AWS_SECRET_ACCESS_KEY=your-secret
AWS_REGION=your-bucket-region
S3_BUCKET_NAME=your-bucket
SECRET_KEY=generate-with-python-secrets
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=your-email@gmail.com
SMTP_PASSWORD=your-gmail-app-password
SMTP_FROM_EMAIL=your-email@gmail.com
SMTP_FROM_NAME=your-organization
FRONTEND_URL=http://localhost:3001
ADMIN_EMAILS=your-email@example.com
```

Generate secret: `python -c "import secrets; print(secrets.token_urlsafe(32))"`

### Run
```bash
docker compose up --build
```

Open http://localhost:3001. The Jargon Translator and Conversation Coach are available without login. Create an account to access the full platform.

### Stop
```bash
docker compose down      # Stop
docker compose down -v   # Stop and reset database
```

### Test
The backend has a small regression suite (care-session isolation, authentication and tokens, request limits). See [backend/tests/README.md](backend/tests/README.md) for the one-time database setup, then:
```bash
docker compose run --rm --no-deps \
  -e DATABASE_URL=postgresql://aretacare:password@db:5432/aretacare_test \
  -e DEBUG=false -e REDIS_URL= \
  backend sh -c "pip install --quiet --user -r requirements-dev.txt && python -m pytest"
```

### Changing backend dependencies
Edit `backend/requirements.in`, then regenerate the lockfile with the `pip-compile` command at the top of that file and commit both files. `backend/requirements.txt` is generated; do not edit it by hand.

---

## Architecture

| Layer | Technology |
|-------|------------|
| Frontend | React 18, Vite, Tailwind CSS |
| iOS App | SwiftUI (iOS 17+), `@Observable @MainActor` ViewModels, XcodeGen, KeychainAccess, MarkdownUI, RevenueCat (subscriptions), WebRTC (Talk), CarPlay (iOS 26.4+), iPad-optimized layouts |
| Backend | FastAPI, SQLAlchemy, PostgreSQL + pgvector (33 tables), Redis (shared rate limiting) |
| AI | OpenAI GPT-6.2 Sol (chat, Fast tier), GPT-Live-1.1 with GPT-6 Luna (Talk), gpt-transcribe, text-embedding-3-small |
| Storage | AWS S3 |
| Monitoring | Sentry (errors/crashes, strict PII scrubbing, disabled without a DSN) |
| Deployment | Docker Compose, Render |

**Key Patterns:**
- 160K context window with prioritized loading (messages + tiered journal + semantic journal retrieval + health profile)
- Cascade deletes (user/care session deletion removes all data + S3 files)
- Auto-migrations on startup
- Backend dependencies installed from a hashed lockfile (`backend/requirements.in` → `backend/requirements.txt`)
- CI runs the backend tests and frontend build on every push and pull request, and the iOS build on every push and pull request that changes the iOS app
- Centralized AI config in `backend/app/config/ai_config.py`

---

## Project Structure

```
aretacare/
├── backend/app/
│   ├── api/          # FastAPI routes
│   ├── config/       # AI configuration
│   ├── core/         # Auth, migrations, config
│   ├── models/       # SQLAlchemy models (32 tables, plus migration_history)
│   ├── schemas/      # Pydantic schemas
│   └── services/     # Business logic
├── backend/tests/    # pytest suite (see backend/tests/README.md)
├── frontend/src/
│   ├── pages/        # React pages
│   ├── components/   # UI components
│   ├── contexts/     # State management
│   └── services/     # API client
├── ios/AretaCare/
│   ├── App/          # Entry point, content view
│   ├── Core/         # Auth, networking, models, constants
│   └── Features/     # SwiftUI views + ViewModels per feature
├── docs/             # Documentation
├── docker-compose.yml
└── render.yaml       # Production deployment
```

---

## Documentation

| Document | Description |
|----------|-------------|
| [SECURITY.md](SECURITY.md) | Vulnerability reporting |
| [docs/SETUP_GUIDE.md](docs/SETUP_GUIDE.md) | AWS, OpenAI, and iOS setup |
| [docs/API_USAGE.md](docs/API_USAGE.md) | API reference |
| [docs/SAFETY_GUIDELINES.md](docs/SAFETY_GUIDELINES.md) | AI safety requirements |
| [docs/AWS_IAM_POLICY.md](docs/AWS_IAM_POLICY.md) | S3 permissions |
| [docs/EMAIL_SETUP.md](docs/EMAIL_SETUP.md) | Email configuration |
| [docs/FEEDBACK_SYSTEM.md](docs/FEEDBACK_SYSTEM.md) | Feedback form and hCaptcha |
| [docs/SECURITY_IMPLEMENTATION.md](docs/SECURITY_IMPLEMENTATION.md) | Security details |
| [backend/tests/README.md](backend/tests/README.md) | Running the backend tests |

---

## Deployment

Deploy to Render using `render.yaml`:

1. Push to GitHub
2. Connect in Render dashboard
3. Set environment variables: `OPENAI_API_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `S3_BUCKET_NAME`, `ADMIN_EMAILS` (optional: `SENTRY_DSN` for error monitoring)
4. Deploy

Database migrations run automatically on startup. The frontend production build requires `VITE_HCAPTCHA_SITE_KEY` to be set, and Render deploys wait for the CI checks on the commit to pass.

---

## License

MIT with Commons Clause restrictions. See `LICENSE` and `COMMONS-CLAUSE.md`.

---

*Built for patients and caregivers.*
