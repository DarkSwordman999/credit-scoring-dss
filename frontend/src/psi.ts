/** PSI v2 separates historical, retrospective and actual PD populations. */
export type PsiStatus = "normal" | "warning" | "action" | "insufficient_data" |
  "legacy_reference" | "incompatible_reference" | "overlapping_reference" |
  "future_reference" | "incomplete_cohort" | "legacy_report";
export interface PsiSeries { value: number | null; status: PsiStatus; n: number; counts?: number[] }
export interface PsiStability {
  version: number | string | null;
  status?: PsiStatus;
  historical_psi?: number | null;
  retrospective?: PsiSeries;
  actual?: PsiSeries;
  reference?: { period?: [string | null, string]; model_version?: number; retrospective?: { n?: number }; actual?: { n?: number } } | null;
  calls?: number;
  complete_calls?: number;
  repeat_calls?: number;
  unique?: number;
  unscorable?: number;
}
const statusLabels: Record<PsiStatus, string> = {
  normal: "норма", warning: "внимание", action: "действие",
  insufficient_data: "недостаточно данных", legacy_reference: "устаревший эталон",
  incompatible_reference: "несовместимый эталон или эталон отсутствует",
  overlapping_reference: "пересечение периодов", future_reference: "эталон из будущего",
  incomplete_cohort: "неполная когорта", legacy_report: "исторический отчёт",
};
export const psiLabel = (status?: string | null) =>
  statusLabels[status as PsiStatus] ?? "статус неизвестен";
export const psiAvailable = (status?: string | null) =>
  status === "normal" || status === "warning" || status === "action";
