import type { RefusalReason, TermsComparison, TermsRow } from "./applicationTypes";

export const refusalLabels: Record<RefusalReason, string> = {
  not_disclosed: "Причина не раскрывается",
  eligibility: "Не соответствует требованиям кредитования",
  insufficient_verification: "Не подтверждена необходимая информация",
  affordability: "Не подтверждена возможность обслуживания кредита",
};
export const overrideLabels: Record<string, string> = {
  outcome_changed: "изменена категория решения",
  amount_increased: "сумма выше рекомендации",
  rate_decreased: "ставка ниже рекомендации",
  term_changed: "изменён срок",
  pdn_band_changed: "изменён диапазон ПДН",
  financial_basis_missing: "не подтверждена финансовая база",
};
export const basisLabels: Record<TermsComparison["basis_status"], string> = {
  available: "Сохранённая финансовая база оценки",
  missing_income: "Доход не подтверждён",
  missing_obligations: "Не известен размер текущих обязательств",
  no_scoring: "Нет сохранённой оценки",
  unlinked_legacy_decision: "Историческое решение не связано с оценкой",
};
export function proposedTerms(terms: TermsComparison | null | undefined, amount?: number, months?: number, rate?: number): TermsRow | null {
  if (!terms || !amount || !months || rate == null || !Number.isFinite(rate) || amount <= 0 ||
      !Number.isInteger(months) || months <= 0 || rate < 0) return null;
  const r = rate / 1200;
  const payment = r === 0 ? amount / months : amount * r / -Math.expm1(-months * Math.log1p(r));
  const pdn = terms.basis_status === "available" && terms.income != null && terms.income > 0 &&
    terms.existing_monthly_payments != null ? (terms.existing_monthly_payments + payment) / terms.income : null;
  const [low, high] = terms.pdn_thresholds;
  return { amount, term_months: months, rate, monthly_payment: payment, pdn,
    pdn_band: pdn == null ? null : pdn < low ? "lt_50" : pdn < high ? "50_to_80" : "ge_80" };
}
