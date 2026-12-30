<div align="center">

# Credit Scoring DSS

[Русский](README.md) · **English**

**Review a loan application, see what drives the risk estimate and record a decision.** This decision support system gives retail lending teams a shared view of the borrower, credit history and proposed terms. The underwriter or credit committee makes the final decision.

[![Release](https://img.shields.io/github/v/release/DarkSwordman999/credit-scoring-dss?filter=v*&label=release)](https://github.com/DarkSwordman999/credit-scoring-dss/releases/latest)
[![Tests and build](https://github.com/DarkSwordman999/credit-scoring-dss/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/DarkSwordman999/credit-scoring-dss/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-336791?logo=postgresql&logoColor=white)
![React 18](https://img.shields.io/badge/React-18-087EA4?logo=react&logoColor=white)
[![Noncommercial license](https://img.shields.io/badge/license-noncommercial-orange)](#license)

| **40** | **13** | **5** | **11** |
|:---:|:---:|:---:|:---:|
| input features | hard-stop rules | risk grades | application states |

[Live demo](https://creditdss-demo.onrender.com/) · [Windows releases](../../releases) · [Run locally](#run-locally) · [User guide](docs/USER_GUIDE.md)

</div>

**Research demonstration only. Bank-portfolio PD calibration and external validity are unconfirmed; not for real lending decisions.** See the [validation plan](docs/VALIDATION_PLAN.md) and [quality evidence](docs/ROLE_TEST_RUN.md).

![Application walkthrough](docs/screenshots/creditdss-demo.gif)

*Real local walkthrough: dashboard, application registry, new application, expert scorecard and audit log. All displayed personal data is fictional; these are not ML evaluation results. (13.3 s, 1440 × 900)*

[Dashboard](docs/screenshots/latest-dashboard.png) · [Registry](docs/screenshots/latest-registry.png) · [New application](docs/screenshots/latest-application.png) · [Scoring](docs/screenshots/latest-score.png) · [Audit](docs/screenshots/latest-audit.png) · [Reproduce](docs/screenshots/README.md)

![Application for ₽170,000 with a risk grade, recommended terms and a breakdown of the score](diagrams/manuals/screens/scr_card.png)

**Why grade B?** The applicant wants to borrow ₽170,000 for 18 months. The scorecard estimates a 2.1% probability of default (PD). Receiving a salary through another bank raises the estimated risk, while a history of on-time payments lowers it. The panel on the right shows how many points each factor contributes.

## From application to decision

![Application, credit checks, scoring and human review](docs/showcase/workflow-en.png)

| 1. Review the queue | 2. Record the decision |
| :--- | :--- |
| [![Department dashboard and committee queue](diagrams/manuals/screens/scr_dash_head.png)](diagrams/manuals/screens/scr_dash_head.png) | [![Underwriter reviewing the proposed loan terms](diagrams/manuals/screens/scr_decision.png)](diagrams/manuals/screens/scr_decision.png) |
| The department head can check the workload, see cases awaiting committee review and inspect recent decisions. | The underwriter can approve the loan, change its terms, decline it or request more documents. |

**Try it locally.** Load the demo data and sign in with `underwriter` using the local credentials printed by `creditdss demo`. In **Заявки** (Applications), open a case awaiting review. Compare the recommendation with the credit file, then select **Принять решение** (Make a decision). Loans above the underwriter’s limit go to the committee.

> The interface and linked manuals are in Russian. The screenshots use fictional applicants. This educational project is unsuitable for real lending decisions.

## How well does the scorecard work?

| Are defaults concentrated in higher risk grades? | Has the applicant pool changed? |
| :--- | :--- |
| [![Portfolio outcomes by risk grade](diagrams/manuals/screens/scr_loans.png)](diagrams/manuals/screens/scr_loans.png) | [![Monthly PSI and Gini trends](diagrams/manuals/screens/scr_monitoring.png)](diagrams/manuals/screens/scr_monitoring.png) |
| Compare predicted and observed default rates for each grade from A to E. | Track shifts in the applicant population with PSI and changes in the scorecard’s ability to rank risk with Gini. |

### Predicted vs. observed defaults

![Predicted default rate of 3.66% versus an observed rate of 7.77%](docs/showcase/comparison-en.png)

The scorecard **underestimated defaults** in a [separate synthetic portfolio check](docs/ROLE_TEST_RUN.md). The observed count was 2.12 times the expected count. Each loan had at least a year of follow-up. Independent validation on a real lending portfolio remains open.

## Evidence and limits

| Capability | Status | Evidence |
|---|---|---|
| Workflow, policy matrix and fallback | Implemented; new evaluations retain the applied rule | [Policy](docs/SCORING_POLICY.md), [tests](backend/tests/test_policy_evidence.py), [state diagram](diagrams/uml_state_0.png) |
| Version gate and monitoring | Gini/Brier non-degradation gate, calibration, KS and PSI; bank validation unconfirmed | [Methodology](docs/METHODOLOGY.md), [monitoring](docs/PD_MONITORING.md) |
| Independent baselines | Protocol ready; authorised real bank data required | [Reproduction](research/docs/LOCAL_SCORECARD_BASELINES.md), [validation plan](docs/VALIDATION_PLAN.md) |
| Audit and privacy | New event hash-chain, masked exports, withdrawal request registration | [Audit](docs/LOGGING.md), [privacy](docs/DATA_PRIVACY.md) |
| External adapters | Demo and contract verification, not a confirmed live banking integration | [Integration](docs/INTEGRATION.md) |
| Public showcase | Anonymous read-only mode; hosting configuration is a separate step | [Public mode](docs/PUBLIC_DEMO.md) |
| Mathematical invariants and load | Deterministic formula/policy audit; 100-user isolated load test | [Mathematical audit](research/docs/SCORECARD_MATH_AUDIT.md), [Locust benchmark and audit chain](docs/benchmarks/CREDITDSS_LOAD_20261230.md) |
| Independent audit remediation | Consistent primary scoring, PSI, valid credit terms, document recovery and resilient forms | [Evidence and remaining limitations (RU)](docs/AUDIT_REMEDIATION_20261230.md) |
| Registry and durable scoring queue | 20 concurrent readers, 100k engineering-test applications: p95 832 → 510 ms; opt-in queue preserves history and avoids duplicate scores | [Registry benchmark](docs/benchmarks/CREDITDSS_REGISTRY_SCALE_20261230.md), [queue](docs/SCORING_DURABLE_QUEUE.md), [integration evidence (RU)](docs/INTEGRATION_REGISTRY_QUEUE_WINDOWS_20261230.md) |
| Portable package | Linux PyInstaller: 12/12 smoke checks, including migration 0005→0009 and restore; actual Windows EXE is checked separately in CI | [Verification (RU)](docs/WINDOWS_RELEASE_VERIFICATION.md) |
| Synthetic history | Workflow testing only, not bank model training | [Demo generation](docs/DEMO_DATA.md) |

## Scoring and review

- **Intake.** Collect borrower details, consent and documents. Request credit bureau and core banking records in parallel, retry unavailable services and check policy rules.
- **Scoring.** An expert scorecard assigns points across 14 borrower characteristics. At 600 points, the odds of repayment versus default are 50 to 1. Every 20 additional points doubles those odds. Risk grade and debt burden inform the recommendation.
- **Decision.** Record the reason for overriding a recommendation, enforce approval limits and send approved loans to the core banking system. Review the audit trail or export reports to XLSX and PDF.
- **Monitoring.** Analysts validate new versions against loans with 12 months of outcomes. A lower Gini than the active version blocks publication. The demo history yielded ROC AUC 0.79 and Gini 0.58. These measure ranking ability, while the comparison above checks absolute risk estimates. [Scoring methodology](docs/METHODOLOGY.md)

## Test results

An isolated [anonymous read-only public showcase](docs/PUBLIC_DEMO.md#english) is implemented; activating it on the existing Render service requires a separately agreed deployment and verification. The results below are historical functional-demo runs. Five concurrent role sessions made 58 requests on Render with no unexpected errors. Two access checks returned HTTP 403 as expected. The 95th percentile response time was 3.39 seconds.

One synthetic application took **1.90 seconds** from creation to simulated disbursement. A separate ₽800,000 case went through the committee in **3.23 seconds**. The [test report](docs/ROLE_TEST_RUN.md) also covers bureau retries and explains why the Bondora comparison could not validate the current scorecard. [API health](https://creditdss-demo.onrender.com/api/health)

## Run locally

**Windows.** Download `CreditDSS-<version>-windows-x64.zip` from [Releases](../../releases), extract it and start `КредитныйСкоринг.exe`. Choose the demo data option on first launch.

**From source** with Python 3.12 and Node.js 22, starting in the repository root with a virtual environment active:

```sh
cd frontend && npm ci && npm run build
cd ../backend && pip install -e ".[dev]"
creditdss demo
creditdss run
```

Open [the app](http://127.0.0.1:8000/) or [API documentation](http://127.0.0.1:8000/api/docs). The local demo accounts are `officer`, `underwriter` (₽1 million limit), `underwriter2` (₽500,000 limit), `head` and `analyst`. The `creditdss demo` command prints the local demo credentials in the terminal. They are for an isolated loopback demo only, never for a public service. Before launching an empty database, set the administrator password using `creditdss init-db --admin-password <unique-password>`.

**Docker Compose** with PostgreSQL, the API, scheduler and nginx:

```sh
cd deploy
cp .env.example .env
# Edit .env to set passwords and the scoring service key before starting.
docker compose up -d --build
docker compose exec api creditdss demo
```

[Administrator guide](docs/ADMIN_GUIDE.md) · [Integrations](docs/INTEGRATION.md) · [Staging tests](docs/STAGING_TESTS.md) · [Release notes](docs/RELEASE_NOTES.md)

## Code and editions

The React and TypeScript client lives in [frontend](frontend/). The [backend](backend/) contains the Python API, business logic and tests. Run `pytest` from `backend` for unit and API tests. The browser tests use Playwright.

- `main` is the full multi-user edition (releases tagged `v*`).
- The [basic releases](../../releases) provide the single-user edition for a credit officer (`basic-v*`).
- Duplicate active applications for the same borrower are rejected transactionally; closed applications remain in history.
- [Basic source edition](editions/basic/README.md) and [operating modes and comparison](docs/editions-and-ml.md) are now part of the same repository.
- [Machine learning research](research/README.md) is integrated in the repository and isolated from the expert scorecard in `main`.

See the [design documentation](reports/README.md) for requirements, process models, UML and delivery planning. [Diagrams](diagrams/) are available separately.

## Security and resilience

- [Security policy (Russian)](SECURITY.md) — headers, rate limits, access controls and Render settings.
- [Verification protocol (Russian)](docs/SECURITY_VERIFICATION.md) — diffs, reproducible tests and local load-test results.

## License

[Noncommercial use only](LICENSE). Personal study, education and research are permitted. Commercial use requires an agreement with the author. The software is provided as is, without warranty.

### Concurrent scoring

Bounded internal batch endpoint, independent database sessions and partial-error handling: [implementation and test protocol (Russian)](docs/PARALLEL_SCORING.md).

### Operational logging

Structured API and scheduler events, request IDs and privacy-safe route templates: [format and verification (Russian)](docs/LOGGING.md).

### Documentation retrieval

[Isolated PostgreSQL + pgvector: methodology, measured results and limits (Russian)](research/retrieval/README.md).

### PD and decision monitoring

[PD calibration and decision overrides (Russian)](docs/PD_MONITORING.md), [ADR](docs/ADR-001-scorecard.md), [incident runbook](docs/RUNBOOK.md). The demo quality figures are synthetic, not independently validated banking performance. The interface does not claim a calibrated individual PD interval.

### Trust and reproducibility package

[Model Card](MODEL_CARD.md) (Russian), `make reproduce` (offline evidence verification, no training or download), [Contributing](CONTRIBUTING.md), [Developer guide](docs/DEVELOPMENT.md), [Data privacy and offline audit](docs/DATA_PRIVACY.md), [Proposed SLO](docs/SLO.md). Research/portfolio software only, not for real lending decisions.
