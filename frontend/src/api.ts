// Обращение к REST API: токен, ошибки на русском, скачивание файлов.

const TOKEN_KEY = "creditdss.token";

export function getToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(t: string | null) {
  try {
    if (t) localStorage.setItem(TOKEN_KEY, t);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    /* без localStorage вход живёт до перезагрузки */
  }
}

export class ApiError extends Error {
  status: number;
  data: unknown;
  constructor(status: number, message: string, data: unknown) {
    super(message);
    this.status = status;
    this.data = data;
  }
}

let onUnauthorized: () => void = () => {};
export function setUnauthorizedHandler(f: () => void) {
  onUnauthorized = f;
}

function message(status: number, data: unknown): string {
  if (data && typeof data === "object" && "detail" in data) {
    if (typeof data.detail === "string") return data.detail;
    if (Array.isArray(data.detail)) {
      return data.detail.map((entry: unknown) => {
        if (!entry || typeof entry !== "object") return "Некорректное значение";
        const field = "loc" in entry && Array.isArray(entry.loc) ? entry.loc.slice(1).join(".") : "";
        const text = "msg" in entry && typeof entry.msg === "string" ? entry.msg : "Некорректное значение";
        return field ? `${field}: ${text}` : text;
      }).join("; ");
    }
  }
  if (status === 403) return "Недостаточно прав";
  if (status >= 500) return "Ошибка сервера";
  return `Ошибка ${status}`;
}

function qs(params?: Record<string, any>): string {
  if (!params) return "";
  const u = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === "") continue;
    if (Array.isArray(v)) v.forEach((x) => u.append(k, String(x)));
    else u.append(k, String(v));
  }
  const s = u.toString();
  return s ? `?${s}` : "";
}

interface RequestOptions {
  signal?: AbortSignal;
  headers?: Record<string, string>;
}

async function request(method: string, url: string, body?: unknown, params?: Record<string, any>, raw = false, options?: RequestOptions) {
  const headers: Record<string, string> = { ...options?.headers };
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  let payload: BodyInit | undefined;
  if (body instanceof FormData || body instanceof URLSearchParams) payload = body;
  else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  const r = await fetch(url + qs(params), { method, headers, body: payload, signal: options?.signal });
  if (r.status === 401 && !url.endsWith("/auth/token")) onUnauthorized();
  if (!r.ok) {
    let data: unknown = null;
    try {
      data = await r.json();
    } catch {
      /* ответ без JSON */
    }
    throw new ApiError(r.status, message(r.status, data), data);
  }
  if (raw) return r;
  const ct = r.headers.get("content-type") || "";
  return ct.includes("json") ? r.json() : r.text();
}

export const api = {
  get: <T = any>(url: string, params?: Record<string, any>, options?: RequestOptions) => request("GET", url, undefined, params, false, options) as Promise<T>,
  post: <T = any>(url: string, body?: unknown, params?: Record<string, any>, options?: RequestOptions) => request("POST", url, body, params, false, options) as Promise<T>,
  put: <T = any>(url: string, body?: unknown) => request("PUT", url, body) as Promise<T>,
  del: <T = any>(url: string) => request("DELETE", url) as Promise<T>,
};

/** Скачать файл (XLSX, PDF, документ, резервная копия) с авторизацией. */
export async function download(url: string, params?: Record<string, any>) {
  const r = (await request("GET", url, undefined, params, true)) as Response;
  const cd = r.headers.get("content-disposition") || "";
  const m = /filename\*=UTF-8''([^;]+)/i.exec(cd) || /filename="?([^";]+)"?/i.exec(cd);
  const name = m ? decodeURIComponent(m[1]) : "file";
  const blob = await r.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}
