import type { Dayjs } from "dayjs";

/** REST contract for the application creation/editing/registration critical path. */
export type ApplicationStatus = "draft" | "registered" | "collecting" | "scoring" | "docs_required" |
  "review" | "committee" | "approved" | "rejected" | "issued" | "client_refused";
export type ConsentKind = "pd" | "bki";

export interface ClientInput {
  last_name: string;
  first_name: string;
  middle_name: string;
  birth_date: string;
  passport_series: string;
  passport_number: string;
  passport_issued: string | null;
  citizenship: string;
  reg_address: string;
  phone: string;
  email: string;
}
export interface EmploymentInput {
  employment_type: "employee" | "self_employed" | "pensioner" | "unemployed";
  employer: string;
  position: string;
  experience_months: number;
  income_confirmed: number;
}
export interface LoanInput {
  product_id: number;
  amount: number;
  term_months: number;
  purpose: string;
  channel: "office" | "online";
  marital_status: "single" | "married" | "divorced" | "widowed";
  dependents: number;
  education: "higher" | "secondary_special" | "secondary";
  housing: "own" | "mortgage" | "rent" | "parents";
}
export interface ConsentInput {
  kind: ConsentKind;
  signed_at: string;
  valid_until: string;
}
export interface ApplicationInput {
  client: ClientInput;
  employment: EmploymentInput;
  application: LoanInput;
  consents: ConsentInput[];
}

export interface EditableApplicationCard {
  revision_id?: number | null;
  revision_status?: "legacy_unknown" | "draft" | "registered" | "review_refresh" | "closed";
  id: number;
  status: ApplicationStatus;
  status_name: string;
  client: ClientInput;
  employment: EmploymentInput;
  application: LoanInput;
  consents: ConsentInput[];
  scoring: { id: number } | null;
}
export interface ClientLookup {
  client: ClientInput;
  applications: { id: number; number: string }[];
}
export interface ApplicationFormValues {
  client: Omit<ClientInput, "birth_date" | "passport_issued"> & {
    birth_date: Dayjs;
    passport_issued?: Dayjs | null;
  };
  employment: EmploymentInput;
  application: LoanInput;
  consent_pd: boolean;
  consent_bki: boolean;
  pd_signed_at?: Dayjs | null;
  pd_valid_until?: Dayjs | null;
  bki_signed_at?: Dayjs | null;
  bki_valid_until?: Dayjs | null;
}

/** Typed evidence and review/decision contract used by the application card. */
export interface PolicySnapshot {
  schema: number;
  basis: string;
  stop_factor_codes?: string[];
  rule?: { risk_class: string; pdn_from: number; pdn_to: number; decision: string; amount_factor: number; rate_add: number };
  recommendation?: string;
  pd_from?: number | null;
  pd_to?: number | null;
  terms_rejection_reason?: string;
}
export interface ScoringEvidence {
  application_revision_id?: number | null;
  evaluation_snapshot_status?: "captured" | "legacy_unknown";
  id: number;
  created_at: string;
  pd: number | null;
  score: number | null;
  risk_class: string | null;
  pdn: number | null;
  stop_factors: { code: string; description: string }[];
  factors: { effect: string; value: string; points: number; contribution: number; label: string; bin: string }[];
  features: { name: string; label: string; value: string }[];
  policy_snapshot?: PolicySnapshot | null;
  recommendation: string;
  recommendation_name: string;
  rec_amount: number | null;
  rec_term: number | null;
  rec_rate: number | null;
  fallback: boolean;
  model_version: number | null;
  model_name: string;
}
export type RefusalReason = "not_disclosed" | "eligibility" | "insufficient_verification" | "affordability";
export interface TermsRow {
  amount: number; term_months: number; rate: number;
  monthly_payment: number | null; pdn: number | null;
  pdn_band: "lt_50" | "50_to_80" | "ge_80" | null;
}
export interface TermsComparison {
  schema: 1;
  policy?: "demo_s11_v2";
  scoring_id: number | null;
  income: number | null;
  income_source: "abs_salary" | "confirmed_income" | "stored_scoring_income" | "unavailable";
  existing_monthly_payments: number | null;
  basis_status: "available" | "missing_income" | "missing_obligations" | "no_scoring" | "unlinked_legacy_decision";
  requested: TermsRow | null;
  recommended: TermsRow | null;
  final: TermsRow | null;
  pdn_thresholds: [number, number];
  comment_min: number;
}
export interface DecisionEvidence {
  scoring_result_id?: number | null;
  application_revision_id?: number | null;
  refusal_reason_code?: RefusalReason | null;
  id: number;
  stage: string;
  outcome: string;
  recommendation: string | null;
  amount: number | null;
  term_months: number | null;
  rate: number | null;
  comment: string;
  created_at: string;
  user: string;
}
export interface DecisionInput {
  outcome: "approve" | "approve_changed" | "reject" | "docs";
  amount?: number;
  term_months?: number;
  rate?: number;
  comment?: string;
  refusal_reason_code?: RefusalReason;
}
export interface ApplicationCardResponse extends EditableApplicationCard {
  number: string;
  identity_is_current?: boolean;
  terms_comparison?: TermsComparison | null;
  legacy_active_conflict?: boolean;
  registered_at: string | null;
  officer: string;
  client: ClientInput & { id: number; full_name: string };
  application: LoanInput & { product: string; base_rate: number };
  privacy_requests_pending?: { kind: ConsentKind; status: string; recorded_at: string }[];
  collection: { status: string; attempts: number; next_attempt_at: string | null; message: string } | null;
  scoring: ScoringEvidence | null;
  scoring_history: { id: number; created_at: string; policy_snapshot?: PolicySnapshot | null }[];
  decisions: DecisionEvidence[];
  actions: string[];
  refusal_reasons: string[];
  issuance?: { operation_id: string; status: "confirmed" | "pending_reconciliation" } | null;
  loan: { contract_number: string; issued_at: string; amount: number; term_months: number; rate: number } | null;
  notifications: { status?: "simulated" | "queued" | "delivered" | "legacy_unknown"; channel: string; recipient: string; text: string; created_at: string }[];
  credit_report: { found: boolean; received_at: string; loans_count: number; active_loans: number;
    total_debt: number; monthly_payments: number; max_dpd: number; current_dpd: number; dpd30_12m: number;
    inquiries_6m: number; history_months: number; bankruptcy: boolean } | null;
  abs: { is_client: boolean; client_since_months: number; salary_project: boolean; salary_avg: number;
    accounts_count: number; deposits_balance: number; bank_loans_count: number } | null;
  verifications: { check: string; passed: boolean; message: string }[];
  documents: { id: number; kind: string; filename: string; size: number; uploaded_at: string }[];
  user_limit: number | null;
}
export interface ApplicationHistoryEntry {
  action: string;
  user: string;
  created_at: string;
  changes?: Record<string, unknown> | null;
}
