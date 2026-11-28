// Which fields of a check result are clearly unhealthy. The same rules as app/diagnosis/gaps.py
// (findings), so the board lights up exactly what flag_gap would call a finding.

type Rule = (value: unknown) => boolean;

const RULES: Record<string, Record<string, Rule>> = {
  account_status: {
    locked: (v) => v === true,
    password_expired: (v) => v === true,
    mfa_locked: (v) => v === true,
    mfa_enrolled: (v) => v === false,
  },
  device_health: {
    compliant: (v) => v === false,
    disk_free_percent: (v) => typeof v === "number" && v < 10,
    cpu_temp_c: (v) => typeof v === "number" && v >= 90,
    antivirus_definitions_age_days: (v) => typeof v === "number" && v > 7,
  },
  vpn_certificate_status: { expired: (v) => v === true },
  vpn_last_session: { last_error: (v) => Boolean(v) },
};

const LISTS: Record<string, (row: Record<string, unknown>) => boolean> = {
  service_status: (row) => row.status !== undefined && row.status !== "operational",
  printer_status: (row) => row.status !== undefined && row.status !== "online",
};

export type Field = { name: string; value: string; finding: boolean };

const show = (v: unknown) => (typeof v === "string" ? v : JSON.stringify(v));

/** A check result as rows of fields, each marked if it is a clear fault. */
export function fields(tool: string, result: unknown): Field[] {
  if (Array.isArray(result)) {
    const test = LISTS[tool];
    return result.map((row) => {
      const r = (row ?? {}) as Record<string, unknown>;
      const label = String(r.name ?? r.id ?? "item");
      const value = r.status !== undefined ? show(r.status) : show(r);
      return { name: label, value, finding: test ? test(r) : false };
    });
  }
  if (result && typeof result === "object") {
    const rules = RULES[tool] ?? {};
    return Object.entries(result as Record<string, unknown>)
      .filter(([k]) => k !== "employee_id" && k !== "device_id")
      .map(([k, v]) => ({ name: k, value: show(v), finding: rules[k] ? rules[k](v) : false }));
  }
  return [{ name: "result", value: show(result), finding: false }];
}
