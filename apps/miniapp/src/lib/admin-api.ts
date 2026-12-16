/**
 * Admin Mini App API client — admin bootstrap + MM5 deactivation cascade.
 *
 * Mirrors the backend endpoints:
 *   GET  /api/v1/me                                              (identity)
 *   GET  /api/v1/admin/masters/                                  (PR #405)
 *   POST /api/v1/admin/masters/<id>/deactivation-preview/        (PR #467)
 *   POST /api/v1/admin/masters/<id>/deactivate/                  (PR #467, owner-only)
 *   POST /api/v1/admin/masters/<id>/reactivate/                  (PR #467, owner-only)
 *
 * Auth mirrors the master surface — MAX initData header + dev-bypass
 * shim. Errors are surfaced as ApiError for consistent UI handling.
 *
 * Spec: docs/design/handoffs/2026-05-18-master-management-handoff.md
 *       §MM1 (roster list) + §MM5 (deactivation cascade).
 */

import { applyIdentityHeaders } from "./auth-headers";
import { ApiError, logApiDetail } from "./api";
import { billingSignalFor, emitSalonBillingSignal } from "./salon-billing-signal";

interface ErrorBody {
  error: string;
  detail: string;
  /**
   * Structured refusal details when the server sends them — the same
   * field `api.ts` already forwards (DRF-2273: the catalog's «что
   * сделать» rides in `details.hint`). Dropping it here left the admin
   * screens with only the English `detail`.
   */
  details?: Record<string, unknown>;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const result = await requestWithResponse<T>(path, init);
  return result.data;
}

interface ResponseEnvelope<T> {
  data: T;
  response: Response;
}

/**
 * Same as ``request`` but exposes the raw ``Response`` so callers can
 * inspect headers (e.g. ``X-Idempotent`` on the invite endpoint). The
 * regular ``request`` helper wraps this so existing call sites stay
 * one-liners. AbortSignal flows through via ``init.signal``.
 */
async function requestWithResponse<T>(
  path: string,
  init: RequestInit = {},
): Promise<ResponseEnvelope<T>> {
  const headers = new Headers(init.headers);
  applyIdentityHeaders(headers);
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  let res: Response;
  try {
    res = await fetch(path, { ...init, headers });
  } catch (err) {
    // Сбой самого fetch — связи нет или ответ не дошёл. Помета, а не новый тип:
    // потребители по-прежнему видят TypeError, а экран записи отличает обрыв
    // от ошибки разбора пришедшего ответа (DRF-2936).
    if (err instanceof TypeError) (err as TypeError & { fetchFailed?: boolean }).fetchFailed = true;
    throw err;
  }
  if (!res.ok) {
    let parsed: ErrorBody = { error: "http_error", detail: res.statusText };
    try {
      parsed = (await res.json()) as ErrorBody;
    } catch {
      /* non-JSON 5xx */
    }
    logApiDetail(res.status, parsed.error, parsed.detail);
    // DRF-2988: заморозка и «нужен тариф Салон» уводят на экран, где их снимают.
    const signal = billingSignalFor(res.status, parsed.error, parsed.details);
    if (signal) emitSalonBillingSignal(signal);
    throw new ApiError(res.status, parsed.error, parsed.detail, parsed.details);
  }
  if (res.status === 204) {
    return { data: undefined as T, response: res };
  }
  const data = (await res.json()) as T;
  return { data, response: res };
}

// --- /api/v1/me ----------------------------------------------------------

export interface MeUser {
  id: string;
  name: string;
  phone_masked: string;
}

export interface MeTenant {
  id: string;
  name: string;
  slug: string;
}

export type RoleSlug =
  "customer" | "master" | "receptionist" | "admin" | "owner";

export interface MeResponse {
  user: MeUser;
  tenant: MeTenant;
  role: RoleSlug | string;
  capabilities: string[];
  is_customer: boolean;
  is_master: boolean;
  is_receptionist: boolean;
  is_admin: boolean;
  is_owner: boolean;
  master_id: string | null;
  landing_path: string;
  /**
   * Solo provider hint — true when the tenant has exactly one distinct
   * active person (the `len(active_staff_user_ids ∪
   * active_master_user_ids) == 1` rule per Tau §3.1). Powered by
   * `is_solo_provider(tenant)` on the backend (W4 PR #760). Frontend
   * uses this to skip the admin/master chooser and render the 8-tab
   * unified solo surface per Tau §5. Optional in the TS type to keep
   * graceful fallback if an older backend ship omits the field —
   * App.tsx treats absence as `false`.
   */
  is_solo_provider?: boolean;
  /**
   * DRF-2254 — «чьё место и кто ведёт услуги»: `Tenant.kind` каталога,
   * единственный источник. `is_solo_provider` выше — только раскладка.
   * Экраны самообслуживания мастера (место, услуги, выбор услуг) на соло-
   * поверхности не рисуются при `"salon"`; `null`/отсутствие — «не знаю»,
   * всё как прежде (авторитетен отказ каталога).
   */
  workspace_kind?: "salon" | "solo" | null;
}

export const getMe = (): Promise<MeResponse> =>
  request("/api/v1/me", { method: "GET" });

// --- /api/v1/admin/day/ --------------------------------------------------

/**
 * One visit on the salon's day.
 *
 * `client_last_initial` is an initial, not a surname, and there is no
 * phone field at all — the backend does not resolve one on this path
 * (DRF-1039).
 */
export interface SalonDayVisit {
  id: string;
  /**
   * Catalog service id — what the slots endpoint takes.
   *
   * Empty when the mirrored booking's Ayla service maps to nothing local.
   * A reschedule cannot be offered then: there is no way to ask which
   * starts are bookable, and offering arbitrary times would be the
   * client inventing availability (§17).
   */
  service_id: string;
  start_at: string | null;
  end_at: string | null;
  duration_min: number;
  status: string;
  service_name: string;
  client_first_name: string;
  client_last_initial: string;
  is_in_progress: boolean;
}

export interface SalonDayMaster {
  master_id: string;
  name: string;
  is_active: boolean;
  visits: SalonDayVisit[];
}

export interface SalonDaySummary {
  total: number;
  upcoming: number;
  completed: number;
  released: number;
}

export interface SalonDayResponse {
  date: string;
  timezone: string;
  summary: SalonDaySummary;
  masters: SalonDayMaster[];
  /**
   * Visits whose specialist matches no catalog master. Surfaced rather
   * than dropped — a booking nobody can see is the failure the salon
   * surface exists to prevent.
   */
  orphan_visits: SalonDayVisit[];
}

/** Statuses that mean the slot was freed — rendered struck through. */
export const RELEASED_VISIT_STATUSES: ReadonlySet<string> = new Set([
  "cancelled",
  "no_show",
]);

/**
 * GET /api/v1/admin/day/ — every master's visits for one calendar day.
 *
 * `date` is `YYYY-MM-DD` in the tenant's timezone; omit it for the
 * salon's today (which is not necessarily the server's today).
 */
export const getSalonDay = (
  date?: string,
  init: { signal?: AbortSignal } = {},
): Promise<SalonDayResponse> => {
  const qs = date ? `?date=${encodeURIComponent(date)}` : "";
  return request<SalonDayResponse>(`/api/v1/admin/day/${qs}`, {
    method: "GET",
    signal: init.signal,
  });
};

// --- POST /api/v1/admin/bookings/ (UX contract §18) -----------------------

/**
 * What happened to a submitted booking.
 *
 * Mirrors `SubmitOutcome` in `booking-draft.ts` and the backend's
 * `outcome` field. The backend sends it explicitly rather than letting
 * the client infer it from a status code, because a code is lossy: 409
 * could be «slot taken» or «already exists», and the screen must react
 * differently.
 */
export interface CreateBookingResult {
  outcome: "committed" | "conflict" | "blocked" | "pending" | "failed";
  /** Внутренняя причина — нам в журнал, НЕ на экран (DRF-2446, DRF-2453). */
  detail: string;
  /**
   * Слова человеку, если у сервера они согласованы (DRF-2453). Нет
   * подсказки — экран говорит собственную фразу, а не `detail`.
   */
  hint?: string;
  appointment_id?: string;
  /** Returned on `pending` so a retry can be the same write, not a new one. */
  idempotency_key?: string;
}

export interface CreateBookingBody {
  master_id: string;
  service_id: string;
  /** ISO start, as the schedule gave it. */
  start_at: string;
  /** Stable across retries of the same draft — see the screen. */
  idempotency_key: string;
  /** Exactly one of these two paths (§14). */
  client_id?: string;
  client_name?: string;
  client_phone?: string;
}

/**
 * Create the appointment.
 *
 * Never throws on a business outcome — every one of the five is a normal
 * answer the screen renders differently. Only a transport failure throws,
 * and that is itself reported as `pending`: a write that did not answer
 * may still have landed, and «Do not claim creation» cuts both ways.
 */
export const createSalonBooking = async (
  body: CreateBookingBody,
): Promise<CreateBookingResult> => {
  const headers = new Headers({ "Content-Type": "application/json" });
  applyIdentityHeaders(headers);

  let res: Response;
  try {
    res = await fetch("/api/v1/admin/bookings/", {
      method: "POST",
      headers,
      body: JSON.stringify(body),
    });
  } catch {
    return {
      outcome: "pending",
      detail: "нет ответа от сети",
      idempotency_key: body.idempotency_key,
    };
  }

  try {
    const data = (await res.json()) as Partial<CreateBookingResult>;
    if (data.outcome) return data as CreateBookingResult;
    return { outcome: "failed", detail: data.detail ?? "неизвестная ошибка" };
  } catch {
    // A body we cannot read on a write is not evidence that nothing
    // happened. Treat it as unknown rather than as failure.
    return {
      outcome: "pending",
      detail: "ответ не прочитан",
      idempotency_key: body.idempotency_key,
    };
  }
};

// --- POST /api/v1/admin/bookings/<id>/cancel/ (UX contract §19) ----------

/** The salon's closed allowlist of cancellation reasons. */
export const CANCEL_REASONS = [
  { code: "master_unavailable", label: "Мастер не сможет" },
  { code: "tenant_closed_slot", label: "Салон закрыт" },
  { code: "other", label: "Другое" },
] as const;

export type CancelReasonCode = (typeof CANCEL_REASONS)[number]["code"];

export interface CancelBookingResult {
  outcome: "committed" | "conflict" | "blocked" | "pending" | "failed";
  /** Внутренняя причина — нам в журнал, НЕ на экран (DRF-2446, DRF-2453). */
  detail: string;
  /**
   * Слова человеку, если у сервера они согласованы (DRF-2453). Нет
   * подсказки — экран говорит собственную фразу, а не `detail`.
   */
  hint?: string;
  appointment_id?: string;
}

/**
 * Cancel a booking.
 *
 * Same five outcomes as creation and, as there, never throws on a
 * business answer. `pending` carries more weight here than anywhere
 * else: a cancellation reported as failed invites a second press, and a
 * second press on an already-cancelled booking is how a customer gets
 * told twice that their appointment is off.
 */
export const cancelSalonBooking = async (
  appointmentId: string,
  body: { reason_code?: CancelReasonCode; reason?: string } = {},
): Promise<CancelBookingResult> => {
  const headers = new Headers({ "Content-Type": "application/json" });
  applyIdentityHeaders(headers);

  let res: Response;
  try {
    res = await fetch(
      `/api/v1/admin/bookings/${encodeURIComponent(appointmentId)}/cancel/`,
      { method: "POST", headers, body: JSON.stringify(body) },
    );
  } catch {
    return { outcome: "pending", detail: "нет ответа от сети" };
  }

  try {
    const data = (await res.json()) as Partial<CancelBookingResult>;
    if (data.outcome) return data as CancelBookingResult;
    return { outcome: "failed", detail: data.detail ?? "неизвестная ошибка" };
  } catch {
    // Unreadable body on a write is not evidence that nothing happened.
    return { outcome: "pending", detail: "ответ не прочитан" };
  }
};

// --- closing a visit (UX contract §19) -----------------------------------

/** The canonical facts, read straight from the schedule. */
export interface BookingVersion {
  id: string;
  version: number;
  status: string;
  start_datetime: string;
}

export interface AdminBookingDetail extends BookingVersion {
  end_datetime: string;
  duration_min: number;
  service_id: string;
  service_name: string;
  client_first_name: string;
  client_last_initial: string;
  master_id: string;
  master_name: string;
  is_in_progress: boolean;
}

/**
 * GET /api/v1/admin/bookings/<id>/ — the canonical version.
 *
 * Read before the confirmation, never inside the write. `expected_version`
 * protects against acting on a booking that changed since the operator
 * looked at it; a version fetched by the write itself would always match
 * and protect nothing. The human pause between this call and the confirm
 * IS the window the guard covers.
 */
export const getBookingVersion = (
  appointmentId: string,
  init: { signal?: AbortSignal } = {},
): Promise<BookingVersion> =>
  request<BookingVersion>(
    `/api/v1/admin/bookings/${encodeURIComponent(appointmentId)}/`,
    { signal: init.signal },
  );

/**
 * The same canonical GET, with the richer presentation contract required by
 * Salon v2 Appointment Detail. Existing callers that only need optimistic
 * concurrency keep the narrow BookingVersion type.
 */
export const getAdminBookingDetail = (
  appointmentId: string,
  init: { signal?: AbortSignal } = {},
): Promise<AdminBookingDetail> =>
  request<AdminBookingDetail>(
    `/api/v1/admin/bookings/${encodeURIComponent(appointmentId)}/`,
    { signal: init.signal },
  );

export interface CompleteBookingResult {
  outcome: "committed" | "conflict" | "blocked" | "pending" | "failed";
  /** Внутренняя причина — нам в журнал, НЕ на экран (DRF-2446, DRF-2453). */
  detail: string;
  /**
   * Слова человеку, если у сервера они согласованы (DRF-2453). Нет
   * подсказки — экран говорит собственную фразу, а не `detail`.
   */
  hint?: string;
  appointment_id?: string;
}

/**
 * POST /api/v1/admin/bookings/<id>/complete/ — close the visit.
 *
 * `expectedVersion` must be the value the operator was shown. Same five
 * outcomes as the other writes, and the same rule: never throws on a
 * business answer, and `pending` is «unknown», not «failed».
 */
export const completeSalonBooking = (
  appointmentId: string,
  expectedVersion: number,
): Promise<CompleteBookingResult> =>
  settleSalonBooking(appointmentId, "complete", expectedVersion);

/**
 * POST /api/v1/admin/bookings/<id>/no-show/ — «не пришёл» (DRF-1851).
 *
 * Same version rule and the same five outcomes as closure: Ayla's state
 * machine decides, and `pending` is «unknown», not «failed».
 */
export const noShowSalonBooking = (
  appointmentId: string,
  expectedVersion: number,
): Promise<CompleteBookingResult> =>
  settleSalonBooking(appointmentId, "no-show", expectedVersion);

const settleSalonBooking = async (
  appointmentId: string,
  action: "complete" | "no-show",
  expectedVersion: number,
): Promise<CompleteBookingResult> => {
  const headers = new Headers({ "Content-Type": "application/json" });
  applyIdentityHeaders(headers);

  let res: Response;
  try {
    res = await fetch(
      `/api/v1/admin/bookings/${encodeURIComponent(appointmentId)}/${action}/`,
      {
        method: "POST",
        headers,
        body: JSON.stringify({ expected_version: expectedVersion }),
      },
    );
  } catch {
    return { outcome: "pending", detail: "нет ответа от сети" };
  }

  try {
    const data = (await res.json()) as Partial<CompleteBookingResult>;
    if (data.outcome) return data as CompleteBookingResult;
    return { outcome: "failed", detail: data.detail ?? "неизвестная ошибка" };
  } catch {
    return { outcome: "pending", detail: "ответ не прочитан" };
  }
};

/**
 * POST /api/v1/admin/bookings/<id>/reschedule/ — move it.
 *
 * `expectedVersion` is the value the operator was shown, exactly as for
 * closure. `newStartAt` must be a start the schedule offered — the screen
 * picks it from the slots endpoint, and Ayla re-checks at commit anyway.
 */
export const rescheduleSalonBooking = async (
  appointmentId: string,
  expectedVersion: number,
  newStartAt: string,
): Promise<CompleteBookingResult> => {
  const headers = new Headers({ "Content-Type": "application/json" });
  applyIdentityHeaders(headers);

  let res: Response;
  try {
    res = await fetch(
      `/api/v1/admin/bookings/${encodeURIComponent(appointmentId)}/reschedule/`,
      {
        method: "POST",
        headers,
        body: JSON.stringify({
          expected_version: expectedVersion,
          new_start_at: newStartAt,
        }),
      },
    );
  } catch {
    return { outcome: "pending", detail: "нет ответа от сети" };
  }

  try {
    const data = (await res.json()) as Partial<CompleteBookingResult>;
    if (data.outcome) return data as CompleteBookingResult;
    return { outcome: "failed", detail: data.detail ?? "неизвестная ошибка" };
  } catch {
    return { outcome: "pending", detail: "ответ не прочитан" };
  }
};

// --- salon customers (UX contract §13) -----------------------------------

/**
 * A customer as the salon may see them while booking.
 *
 * Name and masked phone, and nothing else. §13: the search «exposes only
 * fields needed to disambiguate a customer» and «must not surface
 * unrelated customers, hidden memory, medical inference, or full
 * history». The raw phone is deliberately absent — on the Ayla side the
 * lookup takes a phone as input and never returns one.
 */
export interface SalonCustomer {
  id: string;
  /** Never blank: an unnamed customer arrives as «Без имени». */
  name: string;
  /**
   * False when `name` is the placeholder rather than a real name.
   *
   * Upstream may hold no name at all — deliberately, since inventing
   * «Клиент №4» would make the record look more certain than it is.
   */
  named: boolean;
  /**
   * Absent today: the canonical lookup returns no phone at all
   * (DRF-1039 — the number is an input, never an output). Decision B-6
   * says the administrator should see a masked one, which this contract
   * cannot currently satisfy; reported, and optional here so that
   * nothing changes on this side when it can.
   */
  phone_masked?: string;
}

/**
 * The search capability is not reachable at all.
 *
 * Distinct from «found nothing» on purpose, and the distinction is the
 * whole point: §13 says «A failed search is not proof that the customer
 * does not exist». A surface that renders an unreachable search as «нет
 * такого клиента» invites the receptionist to create a duplicate of
 * somebody who is already there.
 */
export class CustomerSearchUnavailable extends Error {
  constructor(message = "customer search is not available") {
    super(message);
    this.name = "CustomerSearchUnavailable";
  }
}

/** Minimum the canonical lookup accepts; a shorter query is refused. */
export const CUSTOMER_SEARCH_MIN_QUERY = 2;

/**
 * GET /api/v1/admin/customers/?q=… — search this salon's customers.
 *
 * Matches a name from the start, or a phone **exactly** — a prefix match
 * on digits would turn this into a way to sweep the customer list a few
 * keystrokes at a time, so the canonical lookup does not offer one.
 *
 * Every failure becomes {@link CustomerSearchUnavailable}, never an empty
 * array. §13: «A failed search is not proof that the customer does not
 * exist» — the two look identical on screen and mean opposite things, and
 * getting it wrong creates a duplicate of somebody already in the book.
 */
export const searchSalonCustomers = async (
  query: string,
  init: { signal?: AbortSignal } = {},
): Promise<SalonCustomer[]> => {
  const q = query.trim();
  if (q.length < CUSTOMER_SEARCH_MIN_QUERY) return [];

  let payload: { results?: unknown };
  try {
    payload = await request<{ results?: unknown }>(
      `/api/v1/admin/customers/?q=${encodeURIComponent(q)}`,
      { signal: init.signal },
    );
  } catch (err) {
    // An aborted keystroke is not a failed search — let the caller's
    // abort handling see it unchanged.
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new CustomerSearchUnavailable(
      err instanceof Error ? err.message : undefined,
    );
  }

  if (!Array.isArray(payload.results)) {
    // A success shape we do not recognise is not «nobody matched».
    throw new CustomerSearchUnavailable("unrecognised search payload");
  }
  return payload.results as SalonCustomer[];
};

// --- /api/v1/admin/booking-slots/ ----------------------------------------

/** One bookable start, as the canonical schedule returned it. */
export interface BookingSlot {
  /** `HH:MM` in the salon's timezone — always present. */
  time: string;
  /**
   * Full ISO timestamp when the schedule sent one, otherwise null.
   *
   * Deliberately not reconstructed from `time` on either side: picking a
   * timezone to fill this in would be the client computing an
   * authoritative slot, which UX contract §17 rules out.
   */
  start_at: string | null;
  duration_min: number | null;
}

export interface BookingSlotsResponse {
  date: string;
  /**
   * IANA zone the times are in — the salon's, not the device's.
   *
   * §18 requires the review to state the timezone, and the server is the
   * only party that knows it: a receptionist on holiday still books into
   * the salon's day.
   */
  timezone: string;
  master_id: string;
  service_id: string;
  duration_min: number | null;
  slots: BookingSlot[];
}

/**
 * GET /api/v1/admin/booking-slots/ — bookable starts for one master,
 * one service, one day.
 *
 * All three arguments are required: a slot list that does not know the
 * service is a list of times that mean nothing (§12).
 *
 * The endpoint answers 503 / 502 when the schedule is unreachable rather
 * than an empty list, so callers must treat a thrown ApiError as «could
 * not ask» and NEVER as «no free time» (§16).
 */
export const getBookingSlots = (
  params: { masterId: string; serviceId: string; date: string },
  init: { signal?: AbortSignal } = {},
): Promise<BookingSlotsResponse> => {
  const q = new URLSearchParams({
    master_id: params.masterId,
    service_id: params.serviceId,
    date: params.date,
  });
  return request<BookingSlotsResponse>(
    `/api/v1/admin/booking-slots/?${q.toString()}`,
    {
      method: "GET",
      signal: init.signal,
    },
  );
};

// --- /api/v1/admin/masters/ ----------------------------------------------

export interface MasterListItem {
  id: string;
  name: string;
  specialization: string;
  photo_url: string;
  is_active: boolean;
  invite_status: string;
  last_seen_at: string | null;
  services_count: number;
}

export interface MasterListResponse {
  items: MasterListItem[];
  next_cursor: string | null;
  total_count: number;
}

export interface ListMastersParams {
  is_active?: boolean;
  invite_status?: string[];
  search?: string;
  cursor?: string;
  limit?: number;
}

export const listMasters = (
  params: ListMastersParams = {},
  init: { signal?: AbortSignal } = {},
): Promise<MasterListResponse> => {
  const q = new URLSearchParams();
  if (params.is_active !== undefined) {
    q.set("is_active", params.is_active ? "true" : "false");
  }
  if (params.invite_status && params.invite_status.length > 0) {
    q.set("invite_status", params.invite_status.join(","));
  }
  if (params.search) q.set("search", params.search);
  if (params.cursor) q.set("cursor", params.cursor);
  if (params.limit !== undefined) q.set("limit", String(params.limit));
  const qs = q.toString();
  return request(`/api/v1/admin/masters/${qs ? `?${qs}` : ""}`, {
    method: "GET",
    signal: init.signal,
  });
};

// --- DRF-1597 awaiting verification --------------------------------------

/**
 * Мастер, которого клиент не видит, пока владелица его не подтвердит.
 *
 * Заведённый через админку Ayla мастер приезжает синхронизацией со
 * статусом приглашения `pending` — синхронизация это поле не пишет
 * никогда, а гейт продажи требует `accepted`. До DRF-1597 перевести его
 * могла только Django-админка, то есть человек с доступом к серверу.
 */
export interface AwaitingVerificationMaster {
  id: string;
  name: string;
  specialization: string;
  photo_url: string;
  invite_status: string;
}

export interface AwaitingVerificationResponse {
  items: AwaitingVerificationMaster[];
  count: number;
}

export interface VerifyMastersResult {
  verified: number;
  skipped: number;
  /**
   * Строки, за которые решать нельзя: приглашение выписано лично, и
   * принять его может только сама мастер. Отдельное число, а не часть
   * `skipped`, — «уже принято» и «за неё нельзя» ведут владелицу к
   * разным следующим шагам.
   */
  blocked: number;
  /**
   * Названные владелицей, но не отданные очереди: в архиве, снятые с
   * активности, чужого салона, несуществующие. Молчать о них нельзя —
   * у каждого пропуска должно быть имя (OPEN_DECISIONS §78).
   */
  not_eligible: number;
  /**
   * Подтверждены, но гейт продажи их всё равно не пускает. Обещание
   * кнопки проверено замером, а не выведено из предиката: сегодня список
   * пуст всегда, и если он перестанет быть пустым — это будет видно, а
   * не молча.
   */
  still_hidden: string[];
  remaining: number;
}

export const getMastersAwaitingVerification = (
  init: { signal?: AbortSignal } = {},
): Promise<AwaitingVerificationResponse> =>
  request("/api/v1/admin/masters/awaiting-verification/", {
    method: "GET",
    signal: init.signal,
  });

/**
 * Подтвердить мастеров. Без `masterIds` — всю очередь салона.
 *
 * Только владелец: сервер отвечает 403 админу и ресепшену. Экран это
 * повторяет кнопкой, но решает сервер.
 */
export const verifyMasters = (
  masterIds?: string[],
): Promise<VerifyMastersResult> =>
  request("/api/v1/admin/masters/awaiting-verification/", {
    method: "POST",
    body: JSON.stringify(masterIds ? { master_ids: masterIds } : {}),
  });

// --- MM5 deactivation preview --------------------------------------------

export interface DeactivationFallbackMaster {
  master_id: string;
  name: string;
  does_this_service: boolean;
  is_free_at_slot: boolean;
  match_score: number;
}

export interface DeactivationFutureBooking {
  booking_id: string;
  visit_at: string | null;
  service_name: string;
  service_id: string;
  client_first_name: string;
  client_last_initial: string;
  duration_min: number;
  fallback_masters: DeactivationFallbackMaster[];
}

export interface DeactivationMaster {
  id: string;
  name: string;
  is_active: boolean;
  archived_at: string | null;
}

export interface DeactivationSummary {
  total_future_bookings: number;
  bookings_with_fallback: number;
  bookings_without_fallback: number;
  /**
   * Live future visits the Ayla mirror knows about for this master —
   * independent of what the cascade can act on (DRF-1139).
   */
  mirror_future_bookings?: number;
  /**
   * False when the mirror reports more live future visits than
   * `total_future_bookings`, i.e. this screen cannot see everything it
   * would archive. The backend refuses `/deactivate/` with 409
   * `inventory_incomplete` while this is false, and the UI must not
   * offer the action.
   *
   * Optional so an older backend ship (no such field) degrades to the
   * previous behaviour rather than blocking every deactivation —
   * absence means «unknown», and only an explicit `false` blocks.
   */
  inventory_complete?: boolean;
}

export interface DeactivationPreview {
  master: DeactivationMaster;
  future_bookings: DeactivationFutureBooking[];
  summary: DeactivationSummary;
}

export const previewDeactivation = (
  masterId: string,
): Promise<DeactivationPreview> =>
  request(`/api/v1/admin/masters/${masterId}/deactivation-preview/`, {
    method: "POST",
    body: JSON.stringify({}),
  });

// --- MM5 deactivation execute --------------------------------------------

export type BookingActionKind = "reassign" | "cancel";

export interface BookingActionEntry {
  booking_id: string;
  action: BookingActionKind;
  to_master_id?: string;
}

export interface DeactivationExecuteBody {
  bookings_plan: BookingActionEntry[];
  reason?: string;
  notify_reassigned_masters?: boolean;
  custom_notification_template?: string | null;
}

export interface DeactivationExecuteSummary {
  reassigned_count: number;
  cancelled_count: number;
  customer_notifications_dispatched: number;
  master_notifications_dispatched: number;
}

export interface DeactivationResult {
  master_id: string;
  is_active: boolean;
  archived_at: string | null;
  summary: DeactivationExecuteSummary;
}

export const executeDeactivation = (
  masterId: string,
  body: DeactivationExecuteBody,
): Promise<DeactivationResult> =>
  request(`/api/v1/admin/masters/${masterId}/deactivate/`, {
    method: "POST",
    body: JSON.stringify(body),
  });

// --- MM5 reactivate -------------------------------------------------------

export interface ReactivationResult {
  master_id: string;
  is_active: boolean;
  archived_at: string | null;
}

export const reactivateMaster = (
  masterId: string,
  notifyMaster: boolean,
): Promise<ReactivationResult> =>
  request(`/api/v1/admin/masters/${masterId}/reactivate/`, {
    method: "POST",
    body: JSON.stringify({ notify_master: notifyMaster }),
  });

// --- MM2 invite create ----------------------------------------------------

/**
 * MM2 — POST /api/v1/admin/masters/invite/ (PR #408).
 *
 * Spec: docs/design/handoffs/2026-05-18-master-management-handoff.md §MM2
 * (lines 458-489). Request envelope mirrors the contract; ``role`` is
 * NOT sent (master-only PR — backend rejects other roles).
 *
 * Email contact_method is intentionally absent — the backend currently
 * only accepts ``max_username`` / ``max_phone``; the UI surfaces email
 * as disabled with a «скоро» tooltip per the same spec.
 */
export type InviteContactMethod = "max_username" | "max_phone";
export type InviteSchedulePreset = "default_mon_fri_10_19" | "none";
export type InviteMode = "invite" | "catalog_only";

export interface InviteMasterPayload {
  name: string;
  contact_method: InviteContactMethod;
  contact_value: string;
  services: string[];
  schedule_preset: InviteSchedulePreset;
  mode: InviteMode;
}

export interface InviteMasterResponse {
  master_id: string;
  invite_token: string | null;
  invite_expires_at: string | null;
  fallback_link: string;
  /**
   * DRF-1079: почему `fallback_link` пуст — `"site_domain_unset"`, когда на
   * сервере не задан `SITE_DOMAIN` (ссылка вела бы на localhost и её не
   * отдают), `null` — когда веб-адрес есть или не полагается по режиму.
   */
  fallback_unavailable?: "site_domain_unset" | string | null;
  /**
   * `https://max.ru/<salon bot>?start=master_invite_<token>` — the one
   * thing the owner can actually hand over (DRF-1424, surfaced by
   * DRF-1505).
   *
   * Since §44.4 it is also the ONLY thing: the endpoint no longer
   * attempts a personal message of its own, so nothing reaches the
   * invited master except what the owner sends. This link opens
   * anywhere, needs no authentication to follow, and lands the invitee
   * in a chat with the salon bot.
   *
   * Empty when the deployment has no salon bot with a Mini App name.
   * The backend returns "" rather than a half-built URL on purpose: a
   * missing link is a visible gap, a dead one wastes the invitee's try.
   */
  invite_link: string;
  /**
   * True when the backend returned 200 + ``X-Idempotent: true`` because
   * a matching pending invite already existed within the 7-day window.
   * The modal renders an «уже есть активное приглашение» banner.
   */
  was_idempotent: boolean;
}

export const inviteMaster = async (
  payload: InviteMasterPayload,
): Promise<InviteMasterResponse> => {
  const { data, response } = await requestWithResponse<
    Omit<InviteMasterResponse, "was_idempotent">
  >("/api/v1/admin/masters/invite/", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  const wasIdempotent =
    response.headers.get("X-Idempotent")?.toLowerCase() === "true";
  return { ...data, was_idempotent: wasIdempotent };
};

// --- Catalog services (admin-side fetch) ---------------------------------

/**
 * Admin-side service-list fetch for the MM2 invite modal «Услуги» field.
 *
 * No dedicated ``/api/v1/admin/services`` endpoint exists today (the
 * services-mapping endpoint returns a master×service matrix, not a flat
 * service list). We fall back to ``/api/v1/customer/services`` because
 * it returns the same tenant's active services with the same auth
 * envelope (MaxInitData header + dev-bypass shim), and the «Услуги»
 * field only needs id+name+duration to render checkboxes.
 *
 * Returns ``[]`` on failure so the modal can hide the field with a
 * small notice rather than blocking the whole submit path.
 */
export interface CatalogServiceLite {
  id: string;
  name: string;
  duration_min: number | null;
}

interface CustomerServicesEnvelope {
  services: Array<{
    id: string;
    name: string;
    duration_min: number | null;
  }>;
}

export const getCatalogServicesForAdmin = async (): Promise<
  CatalogServiceLite[]
> => {
  const { data } = await requestWithResponse<CustomerServicesEnvelope>(
    "/api/v1/customer/services",
    { method: "GET" },
  );
  return data.services.map((s) => ({
    id: s.id,
    name: s.name,
    duration_min: s.duration_min,
  }));
};

// --- MM3 master detail / patch / photo / audit -----------------------------

/**
 * Full master detail returned by ``GET /api/v1/admin/masters/<id>/``.
 *
 * Mirrors :func:`apps.admin_api.views._detail_payload`. Keep field
 * names in sync with the backend serializer — silent rename here will
 * just produce ``undefined`` in the UI rather than a typecheck error,
 * so the contract is owned in both repos.
 */
export interface LinkedBotUser {
  id: string;
  display_name: string;
  phone_masked: string;
  last_seen_at: string | null;
}

export interface MasterDetailService {
  id: string;
  name: string;
}

export interface MasterDetail {
  id: string;
  name: string;
  specialization: string;
  bio: string;
  experience: string;
  rating: string | null;
  is_active: boolean;
  invite_status: string;
  mode: string;
  photo_url: string;
  max_handle: string;
  yclients_staff_id: string | null;
  invited_at: string | null;
  archived_at: string | null;
  linked_bot_user: LinkedBotUser | null;
  services: MasterDetailService[];
  // §83 — здесь БЫЛО `working_hours_summary`. Строка приходила из
  // локального зеркала `scheduling.WorkingHours`, а часы клиенту продаёт
  // Ayla, поэтому она описывала не то расписание, по которому продают.
  // Часы теперь берутся отдельным вызовом `getMasterSchedule` — тем же
  // источником, с которого снимается отпечаток подтверждения.
}

interface MasterDetailEnvelope {
  master: MasterDetail;
}

export const getMasterDetail = (
  masterId: string,
  init: { signal?: AbortSignal } = {},
): Promise<MasterDetail> =>
  request<MasterDetailEnvelope>(`/api/v1/admin/masters/${masterId}/`, {
    method: "GET",
    signal: init.signal,
  }).then((env) => env.master);

/**
 * Рабочие часы мастера и состояние их подтверждения (§83).
 *
 * Один день недели в том виде, в каком его отдаёт источник, по которому
 * мастера продают. `break_start` / `break_end` здесь не украшение: перерыв
 * входит в отпечаток, и показать часы без него значило бы просить владелицу
 * заверить то, чего она не видела.
 *
 * `null` во времени означает «не задано», а не «ноль» — рисовать вместо него
 * прочерк или «00:00» нельзя.
 */
export interface MasterScheduleDay {
  day_of_week: number;
  is_working_day: boolean;
  start_time: string | null;
  end_time: string | null;
  break_start: string | null;
  break_end: string | null;
}

/**
 * Состояние подтверждения относительно ИМЕННО ЭТИХ часов.
 *
 * `is_current` — не «подтверждали когда-нибудь», а «подтверждено для этой
 * версии часов». Экран обязан различать: `confirmed_at` без `is_current`
 * означает, что часы изменились после подтверждения и мастера надо
 * подтвердить заново.
 *
 * `fingerprint` возвращается на сервер при нажатии «Расписание верно» —
 * так подтверждается увиденное, а не то, что успело измениться.
 *
 * `block` — причина, по которой нажимать нельзя, словом. `null` значит
 * «можно». Сегодня единственное значение — `no_working_day`.
 */
export interface MasterScheduleConfirmation {
  confirmed_at: string | null;
  confirmed_by: { id: string; name: string } | null;
  is_current: boolean;
  fingerprint: string;
  block: "no_working_day" | null;
}

export interface MasterSchedule {
  source: string;
  days: MasterScheduleDay[];
  has_working_day: boolean;
  confirmation: MasterScheduleConfirmation;
}

interface MasterScheduleEnvelope {
  schedule: MasterSchedule;
}

export const getMasterSchedule = (
  masterId: string,
  init: { signal?: AbortSignal } = {},
): Promise<MasterSchedule> =>
  request<MasterScheduleEnvelope>(
    `/api/v1/admin/masters/${masterId}/schedule/`,
    {
      method: "GET",
      signal: init.signal,
    },
  ).then((env) => env.schedule);

/**
 * «Расписание верно». Отправляет отпечаток показанных часов: если они
 * изменились, сервер ответит `stale_view`, а не подтвердит молча то, чего
 * владелица не видела.
 */
/**
 * Рабочий день мастера глазами салона (DRF-1237, срез A1).
 *
 * Форма — ровно та, что отдаёт `master_api.services.schedule.build_schedule`:
 * салонная ручка это тонкий вид поверх него, а не свой расчёт. Считает сервер;
 * клиент окна НЕ вычисляет — это «клиент выдумывает доступность» (§17).
 *
 * `working_hours` = null означает «в этот день не работает», а не «часы
 * неизвестны»: неизвестность приезжает отказом ручки, а не пустым полем.
 */
export interface MasterDayBooking {
  booking_id: string;
  visit_at: string;
  duration_min: number;
  service_name: string;
  client_first_name: string;
  client_last_initial: string;
  is_in_progress: boolean;
  is_returning_customer: boolean;
}

export interface MasterDayBlock {
  exception_id: string;
  start: string;
  end: string;
  /** lunch | vacation | sick | personal | other */
  reason: string;
  approved: boolean;
}

export interface MasterDayFreeWindow {
  start: string;
  end: string;
  duration_min: number;
}

export interface MasterDayConflict {
  /** double_booking | outside_hours | overlapping_exception */
  type: string;
  booking_id: string;
  description: string;
}

export interface MasterDay {
  date: string;
  is_off_day: boolean;
  working_hours: { start: string; end: string } | null;
  bookings: MasterDayBooking[];
  blocks: MasterDayBlock[];
  free_windows: MasterDayFreeWindow[];
  conflicts: MasterDayConflict[];
}

export interface MasterDaySchedule {
  tenant_tz: string;
  from: string;
  to: string;
  days: MasterDay[];
}

export const getMasterDaySchedule = (
  masterId: string,
  params: { from?: string; to?: string } = {},
  init: { signal?: AbortSignal } = {},
): Promise<MasterDaySchedule> => {
  const qs = new URLSearchParams();
  if (params.from) qs.set("from", params.from);
  if (params.to) qs.set("to", params.to);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return request<MasterDaySchedule>(
    `/api/v1/admin/masters/${masterId}/day-schedule/${suffix}`,
    { method: "GET", signal: init.signal },
  );
};

// --- GET /api/v1/admin/day/frame/ (DRF-1237, срез A2) ---------------------

/**
 * Состояние одного списка интервалов — четыре исхода, а не «есть/нет».
 *
 * `absent` — ключа на проводе нет: контракт разошёлся.
 * `none` — ключ есть, строк нет: сегодня пусто.
 * `parsed` — строки разобраны, они в `rows`.
 * `unreadable` — строки **есть**, но ни одна не опознана.
 *
 * Последнее состояние — причина, по которой их четыре. Форма непустой
 * строки `breaks` не проверена ничем: перерывов на пилоте не завёл никто.
 * Если неопознанная строка приедет сюда пустотой, экран покажет обед
 * рабочим временем — поэтому «пусто» и «не разобрал» обязаны различаться,
 * и экран обязан сказать второе словами.
 */
export type FrameListState = "absent" | "none" | "parsed" | "unreadable";

export interface FrameInterval {
  start: string;
  end: string;
}

/**
 * Список с провода вместе с состоянием — общая форма для всех салонных видов.
 *
 * Одно имя состояния на все списки намеренно: второй набор тех же четырёх
 * слов рядом разошёлся бы с первым молча. Сервер отдаёт ту же форму из
 * `apps/admin_api/services/wire_lists.py`.
 */
export interface WireList<Row> {
  state: FrameListState;
  rows: Row[];
  /** Имена полей, встреченных в неопознанной строке. Не значения. */
  seen_fields: string[];
}

export type FrameList = WireList<FrameInterval>;

export interface SalonFrameMaster {
  specialist_id: string;
  /**
   * Мастер дня салона (`SalonDayMaster.master_id`), которому принадлежит
   * строка (DRF-2933). `specialist_id` — id каталога, а день салона знает
   * мастера по строке зеркала; у соло и склеенного приглашения они разные.
   * `null` — пары в салоне нет; поля нет — прежний сервер.
   */
  master_id?: string | null;
  display_name: string;
  is_working_day: boolean;
  schedule_note: string | null;
  schedule_source: string | null;
  working_intervals: FrameList;
  breaks: FrameList;
  absences: FrameList;
}

/** Закрытие салона на день или его часть (DRF-2933). */
export interface SalonFrameClosure {
  /** «ЧЧ:ММ»; `null` — с начала дня. */
  start: string | null;
  /** «ЧЧ:ММ»; `null` — до конца дня. */
  end: string | null;
  is_full_day: boolean;
  reason: string;
}

export interface SalonDayFrame {
  date: string | null;
  source: string;
  /** Закрытия салона на эту дату; поля нет — прежний сервер. */
  closures?: WireList<SalonFrameClosure>;
  masters: SalonFrameMaster[];
  /** Какие списки экран не вправе показать полными. */
  unreadable_lists: string[];
}

/**
 * Смены, перерывы и отсутствия всех мастеров салона за один день.
 *
 * Записей здесь НЕТ намеренно: визиты берутся из `getSalonDay()`, который
 * читает зеркало. Два источника записей на одном экране — то самое
 * расхождение, ради недопущения которого зеркало и читается.
 */
// --- GET /api/v1/admin/masters/<id>/exceptions/ (DRF-1240, чтение) --------

export interface MasterExceptionRow {
  id: string;
  date: string;
  is_working_day: boolean;
  /** Часы только у рабочего дня: «не работаю» с часами — противоречие. */
  start: string | null;
  end: string | null;
  /**
   * Перерыв даты и факт заметки (DRF-2936) — чем изменение отличается от
   * шаблона кроме часов. Текст заметки не отдаётся: экрану нужен только факт,
   * а ответ читает и ресепшн. Необязательны: прежний сервер их не отдавал.
   */
  break_start?: string | null;
  break_end?: string | null;
  has_note?: boolean;
}

export interface MasterTimeOffRow {
  id: string;
  /** ISO со смещением САЛОНА, не браузера. */
  start_at: string;
  end_at: string;
  reason: string;
}

export interface SalonClosureRow {
  id: string;
  date: string;
  start: string | null;
  end: string | null;
  reason: string;
}

export interface MasterExceptions {
  from: string;
  to: string;
  exceptions: WireList<MasterExceptionRow>;
  time_off: WireList<MasterTimeOffRow>;
  closures: WireList<SalonClosureRow>;
  unreadable_lists: string[];
  /**
   * Может ли этот человек отсюда менять время мастера — отгулы и изменения
   * на дату (DRF-2607, запись от его имени). Говорит СЕРВЕР, а не догадывается
   * экран: владелец или администратор И Mini App из салонного бота — тот же
   * ответ, что даст запись (DRF-2936). Недельный шаблон не пишется нигде.
   */
  writable: boolean;
}

/** Что уже назначено мастеру: исключения, недоступность, закрытия салона. */
export const getMasterExceptions = (
  masterId: string,
  params: { from?: string; to?: string } = {},
  init: { signal?: AbortSignal } = {},
): Promise<MasterExceptions> => {
  const qs = new URLSearchParams();
  if (params.from) qs.set("from", params.from);
  if (params.to) qs.set("to", params.to);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return request<MasterExceptions>(
    `/api/v1/admin/masters/${masterId}/exceptions/${suffix}`,
    { method: "GET", signal: init.signal },
  );
};

// --- GET /api/v1/admin/masters/<id>/schedule/impact/ (§142, срез В) --------

export interface ScheduleImpactRow {
  appointment_id: string;
  /** ISO со смещением САЛОНА — печатать срезом, не через Date. */
  start_local: string;
  end_local: string;
  service_name: string | null;
  status: string | null;
  payment_status: string | null;
  refund_percent_if_cancelled: number | null;
}

export interface ScheduleImpact {
  start_at: string;
  end_at: string;
  timezone: string | null;
  bookings: WireList<ScheduleImpactRow> & {
    /**
     * Сколько строк Ayla прислала, а мы не разобрали. Здесь предмет — сколько
     * людей затронет закрытие, и молча выброшенная строка занижает вред:
     * «затронет одну», когда затронет две.
     */
    unreadable_rows: number;
  };
  /**
   * Может ли этот человек отсюда менять время мастера (тот же ответ, что у
   * `MasterExceptions.writable`). Закрытие времени, которое никого не
   * вытесняет, пишется из «Рабочего времени» (DRF-2936); решение по каждой
   * затронутой записи — по-прежнему в Pro App (`next_step`).
   */
  writable: boolean;
  next_step: "pro_app";
}

/**
 * Какие записи вытеснит закрытие времени мастера — показ, не действие.
 *
 * Окно — датой и часами САЛОНА; смещение прикладывает сервер по поясу
 * салона. Экран не вычисляет смещение сам: это та ошибка, из-за которой
 * хронология показывала «11:00» вместо «14:00».
 */
export const getScheduleImpact = (
  masterId: string,
  params: { date: string; from: string; to: string },
  init: { signal?: AbortSignal } = {},
): Promise<ScheduleImpact> => {
  const qs = new URLSearchParams(params);
  return request<ScheduleImpact>(
    `/api/v1/admin/masters/${masterId}/schedule/impact/?${qs.toString()}`,
    { method: "GET", signal: init.signal },
  );
};

// --- Запись времени мастера салона (DRF-2607, экран DRF-2936) ----------------
//
// Пишется от имени человека: его initData меняется в каталоге на короткий
// токен. Отказы — машинными кодами, слова экрану даёт экран:
//   403 salon_write_refused — «нет прав» и «токен не выдан» одним кодом;
//   401 stale — запуск Mini App слишком старый для записи (≈10 минут);
//   409 has_active_appointments — в периоде живые записи, ничего не записано;
//   503 salon_write_outcome_unknown — ушло, ответ потерян: могло записаться.

/** Строка изменения на дату — как её хранит каталог. */
export interface DateExceptionRow {
  id: string;
  date: string;
  is_working_day: boolean;
  start_time: string | null;
  end_time: string | null;
  break_start: string | null;
  break_end: string | null;
  note: string;
}

/**
 * Изменение на одну дату: другие часы или «не работает». Недельный шаблон не
 * меняется. Строка на (мастер, дата) одна: повтор заменяет её, а не множит.
 */
export const putDateException = (
  masterId: string,
  body: { date: string; is_working_day: boolean; start_time?: string; end_time?: string },
): Promise<DateExceptionRow> =>
  request<{ data: DateExceptionRow }>(
    `/api/v1/admin/masters/${encodeURIComponent(masterId)}/date-exceptions/`,
    { method: "PUT", body: JSON.stringify(body) },
  ).then((env) => env.data);

/** Вернуть дату к недельному шаблону. Изменения на дату нет — 404. */
export const deleteDateException = (masterId: string, date: string): Promise<void> =>
  request<void>(
    `/api/v1/admin/masters/${encodeURIComponent(masterId)}/date-exceptions/${encodeURIComponent(date)}/`,
    { method: "DELETE" },
  );

export interface CreatedTimeOff {
  /** Строка в поясе САЛОНА — как у `getMasterExceptions`. */
  row: MasterTimeOffRow;
  /** Такой интервал уже стоял: сервер вернул его и ничего не записал. */
  existing: boolean;
}

/**
 * Недоступность мастера внутри даты — датой и часами САЛОНА (`to` может быть
 * `24:00`, конец суток). Смещение прикладывает сервер.
 */
export const createTimeOff = (
  masterId: string,
  body: { date: string; from: string; to: string; reason: string },
): Promise<CreatedTimeOff> =>
  request<{ data: MasterTimeOffRow; existing?: boolean }>(
    `/api/v1/admin/masters/${encodeURIComponent(masterId)}/time-off/`,
    { method: "POST", body: JSON.stringify(body) },
  ).then((env) => ({ row: env.data, existing: env.existing === true }));

export const deleteTimeOff = (masterId: string, timeOffId: string): Promise<void> =>
  request<void>(
    `/api/v1/admin/masters/${encodeURIComponent(masterId)}/time-off/${encodeURIComponent(timeOffId)}/`,
    { method: "DELETE" },
  );

export const getSalonDayFrame = (
  date?: string,
  init: { signal?: AbortSignal } = {},
): Promise<SalonDayFrame> => {
  const qs = date ? `?date=${encodeURIComponent(date)}` : "";
  return request<SalonDayFrame>(`/api/v1/admin/day/frame/${qs}`, {
    method: "GET",
    signal: init.signal,
  });
};

export const confirmMasterSchedule = (
  masterId: string,
  fingerprint: string,
): Promise<MasterSchedule> =>
  request<MasterScheduleEnvelope>(
    `/api/v1/admin/masters/${masterId}/schedule/confirm/`,
    {
      method: "POST",
      body: JSON.stringify({ fingerprint }),
    },
  ).then((env) => env.schedule);

/**
 * PATCH body for ``/api/v1/admin/masters/<id>/``. Only fields the
 * backend whitelists in ``PATCH_EDITABLE_FIELDS`` belong here. The
 * MM3 inline-edit flow sends a single field at a time, but the type
 * stays a ``Partial`` so future bulk-save lands cleanly.
 *
 * Constraints (server-enforced — UI mirrors them for fast feedback):
 *   - ``name``           — non-blank, ≤ 200 chars
 *   - ``specialization`` — ≤ 255 chars (blank OK)
 *   - ``bio``            — ≤ 1000 chars server-side; UI caps at 280 per
 *     §MM3 line 531 «280 символов max»
 *   - ``experience``     — ≤ 255 chars
 *   - ``is_active``      — boolean; setting ``False`` requires Owner
 */
export interface MasterPatchPayload {
  name: string;
  specialization: string;
  bio: string;
  experience: string;
  is_active: boolean;
}

export const patchMaster = (
  masterId: string,
  patch: Partial<MasterPatchPayload>,
): Promise<MasterDetail> =>
  request<MasterDetailEnvelope>(`/api/v1/admin/masters/${masterId}/`, {
    method: "PATCH",
    body: JSON.stringify(patch),
  }).then((env) => env.master);

/**
 * Multipart photo upload — JPEG / PNG / WebP, ≤ 10 MB. Mirrors
 * :func:`apps.admin_api.views.master_photo_upload`. The browser sets
 * the multipart Content-Type boundary automatically when ``body`` is
 * a ``FormData`` instance, so we must NOT pre-set Content-Type in the
 * shared ``request`` helper. We hit the lower-level ``fetch`` here
 * because ``request`` defaults to ``application/json`` when ``body``
 * is present.
 */
export interface MasterPhotoUploadResponse {
  photo_url: string;
}

export const uploadMasterPhoto = async (
  masterId: string,
  file: File,
): Promise<MasterPhotoUploadResponse> => {
  const formData = new FormData();
  formData.append("photo", file);
  const headers = new Headers();
  applyIdentityHeaders(headers);
  // No Content-Type — let fetch set the multipart boundary.
  const res = await fetch(`/api/v1/admin/masters/${masterId}/photo/`, {
    method: "POST",
    headers,
    body: formData,
  });
  if (!res.ok) {
    let parsed: ErrorBody = { error: "http_error", detail: res.statusText };
    try {
      parsed = (await res.json()) as ErrorBody;
    } catch {
      /* non-JSON 5xx */
    }
    // DRF-2439: сегодня сервер здесь `details` не присылает — аргумент
    // добавлен, чтобы поле не потерялось молча, когда начнёт. Правило
    // живёт в помощнике `requestWithResponse`, а этот `fetch` написан руками — multipart (boundary ставит браузер),
    // то есть мимо помощника: `POST admin/masters/<id>/photo/`.
    throw new ApiError(res.status, parsed.error, parsed.detail, parsed.details);
  }
  return (await res.json()) as MasterPhotoUploadResponse;
};

/**
 * Audit feed row — mirrors the backend builder in
 * :func:`apps.admin_api.views.master_audit_feed`.
 *
 * ``action`` is the registered slug from
 * :mod:`apps.events.vocabulary` (e.g. ``master.profile_updated_by_admin``).
 * ``payload`` carries event-specific extras; the MM3 UI reads
 * ``fields_changed`` for the profile-update row.
 */
export interface AuditEvent {
  id: string;
  action: string;
  actor_id: string | null;
  actor_role: string | null;
  occurred_at: string;
  payload: Record<string, unknown>;
}

export interface AuditFeedResponse {
  items: AuditEvent[];
  next_cursor: string | null;
}

export const getMasterAudit = (
  masterId: string,
  cursor?: string,
  init: { signal?: AbortSignal } = {},
): Promise<AuditFeedResponse> => {
  const q = new URLSearchParams();
  if (cursor) q.set("cursor", cursor);
  q.set("limit", "10");
  return request<AuditFeedResponse>(
    `/api/v1/admin/masters/${masterId}/audit/?${q.toString()}`,
    { method: "GET", signal: init.signal },
  );
};

// --- MM4 services ↔ masters matrix --------------------------------------

/**
 * Service row inside the services-mapping payload. Mirrors
 * :func:`apps.admin_api.views_services_mapping.services_mapping_get` ’s
 * service serializer. ``price_from`` is a Decimal string on the wire
 * (``"1500.00"``) — keep as string so we don't lose precision; the UI
 * formats with ``Intl.NumberFormat`` when rendering.
 */
export interface ServicesMappingService {
  id: string;
  name: string;
  duration_min: number;
  price_from: string | null;
  is_active: boolean;
}

/**
 * Master row inside the services-mapping payload. Mirrors
 * :func:`services_mapping_get` ’s master serializer.
 */
export interface ServicesMappingMaster {
  id: string;
  name: string;
  is_active: boolean;
  invite_status: string;
}

export interface ServicesMappingPair {
  master_id: string;
  service_id: string;
}

export interface ServicesMappingOrphans {
  services_without_masters: string[];
  masters_without_services: string[];
}

/**
 * GET /api/v1/admin/services-mapping/ — full matrix snapshot.
 *
 * Spec: docs/design/handoffs/2026-05-18-master-management-handoff.md §MM4
 * backend contract (lines 656-672). Backend impl: PR #411.
 *
 * ``snapshot_token`` is opaque HMAC-Option-A token (see backend
 * docstring); resend with POST /bulk/ to enable conflict detection.
 */
export interface ServicesMappingPayload {
  services: ServicesMappingService[];
  masters: ServicesMappingMaster[];
  mapping: ServicesMappingPair[];
  orphans: ServicesMappingOrphans;
  snapshot_token: string;
}

/**
 * POST /api/v1/admin/services-mapping/bulk/ — diff apply payload.
 *
 * ``changes`` carries enable/disable per cell; backend dedupes no-ops
 * (asking to enable an already-enabled pair is silently dropped from
 * ``applied`` count). ``snapshot_token`` is optional but recommended —
 * omit only for first save when GET hasn't completed yet (we won't hit
 * this path in the UI).
 */
export interface ServicesMappingChange {
  service_id: string;
  master_id: string;
  enabled: boolean;
}

export interface ServicesMappingBulkBody {
  changes: ServicesMappingChange[];
  snapshot_token?: string;
}

export interface ServicesMappingConflictEntry {
  service_id: string;
  master_id: string;
  current_value: boolean;
  your_value: boolean;
  changed_by: string | null;
  changed_at: string | null;
}

/**
 * POST /api/v1/admin/services-mapping/bulk/ — 200 OK response.
 *
 * ``applied`` is the count of (master, service) pairs whose stored
 * state actually changed. ``new_snapshot_token`` is the post-write
 * token; pass it on the next /bulk/ call to chain edits without a
 * re-fetch.
 */
export interface ServicesMappingBulkResult {
  applied: number;
  conflicts: [];
  new_snapshot_token: string;
}

/**
 * POST /api/v1/admin/services-mapping/bulk/ — 409 Conflict response.
 *
 * Wrapped in ApiError by the shared ``request`` helper (status >= 400
 * throws), but the body carries the conflict array. Callers MUST parse
 * the ApiError's response separately — the helper below uses
 * ``fetch`` directly to surface both the parsed body and the 409.
 */
export interface ServicesMappingConflictResponse {
  applied: 0;
  conflicts: ServicesMappingConflictEntry[];
}

export const getServicesMapping = (
  init: { signal?: AbortSignal } = {},
): Promise<ServicesMappingPayload> =>
  request<ServicesMappingPayload>("/api/v1/admin/services-mapping/", {
    method: "GET",
    signal: init.signal,
  });

/**
 * POST /bulk/. Returns the parsed success body OR a tagged conflict
 * envelope (status 409). Any other non-2xx becomes an ApiError throw.
 *
 * Why bypass ``request``: the shared helper throws on any non-2xx, so
 * 409's structured body (with the conflict array) would be flattened
 * into ApiError's ``detail`` string. Conflict resolution needs the
 * full conflict[] array — preserve it via direct ``fetch``.
 */
export interface ServicesMappingConflictEnvelope extends ServicesMappingConflictResponse {
  __conflict: true;
}

export const patchServicesMapping = async (
  body: ServicesMappingBulkBody,
): Promise<ServicesMappingBulkResult | ServicesMappingConflictEnvelope> => {
  const headers = new Headers();
  headers.set("Content-Type", "application/json");
  applyIdentityHeaders(headers);

  const res = await fetch("/api/v1/admin/services-mapping/bulk/", {
    method: "POST",
    headers,
    body: JSON.stringify(body),
  });

  if (res.status === 409) {
    const data = (await res.json()) as ServicesMappingConflictResponse;
    return { ...data, __conflict: true };
  }
  if (!res.ok) {
    let parsed: ErrorBody = { error: "http_error", detail: res.statusText };
    try {
      parsed = (await res.json()) as ErrorBody;
    } catch {
      /* non-JSON 5xx */
    }
    // DRF-2439: сегодня сервер здесь `details` не присылает — аргумент
    // добавлен, чтобы поле не потерялось молча, когда начнёт. Правило
    // живёт в помощнике `requestWithResponse`, а этот `fetch` написан руками — снимок матрицы посылается целиком,
    // то есть мимо помощника: `POST admin/services-mapping/bulk/`.
    throw new ApiError(res.status, parsed.error, parsed.detail, parsed.details);
  }
  return (await res.json()) as ServicesMappingBulkResult;
};

// --- M3-admin: availability requests approve/reject (PR #521 backend) -----

/**
 * Availability request row — mirrors the JSON shape emitted by
 * :func:`apps.admin_api.services.availability.list_pending_for_admin`.
 *
 * Status uses the model's `ScheduleChangeRequest.Status` lowercase
 * slugs. Only the three values the admin surface ever shows are
 * declared as literals — `cancelled` / `auto_escalated` are out-of-scope
 * for this UI but fall through the `string` widening (defence in depth).
 */
export interface AvailabilityRequestItem {
  request_id: string;
  master_id: string | null;
  master_name: string;
  requested_start: string | null;
  requested_end: string | null;
  reason_class: string;
  reason_text: string;
  status: "pending" | "approved" | "rejected" | string;
  created_at: string;
  decided_at: string | null;
  decided_by_name: string;
  resolution_note: string;
}

export interface AvailabilityListResponse {
  items: AvailabilityRequestItem[];
  next_cursor: string | null;
}

/**
 * 409 envelope from approve/reject.
 *
 * DRF-2453: конфликтующие даты теперь приходят СТРУКТУРНО —
 * ``details.dates`` (`admin_api/services/availability.py`). Раньше они
 * ехали внутри английской фразы, и мы доставали их регуляркой: предложение
 * не канал данных, перепишут формулировку — даты пропадут молча.
 *
 * Разбор фразы оставлен запасным ходом ровно на время выкладки: сервер
 * старше этого листа структурного поля ещё не шлёт. Когда выложится —
 * `parseDatesFromDetail` и эта строка убираются вместе.
 */
export interface AvailabilityConflict {
  __conflict: true;
  conflict: "already_decided" | "overlap_conflict";
  /** Внутренняя причина — в журнал, не на экран (DRF-2446). */
  detail: string;
  /** Конфликтующие даты: `details.dates` сервера (DRF-2453). */
  dates?: string[];
}

export interface AvailabilityListParams {
  status?: "pending" | "decided" | "all";
  master_id?: string;
  cursor?: string;
  limit?: number;
}

export const getAvailabilityRequests = (
  params: AvailabilityListParams = {},
  init: { signal?: AbortSignal } = {},
): Promise<AvailabilityListResponse> => {
  const q = new URLSearchParams();
  if (params.status) q.set("status", params.status);
  if (params.master_id) q.set("master_id", params.master_id);
  if (params.cursor) q.set("cursor", params.cursor);
  if (params.limit !== undefined) q.set("limit", String(params.limit));
  const qs = q.toString();
  return request<AvailabilityListResponse>(
    `/api/v1/admin/availability-requests/${qs ? `?${qs}` : ""}`,
    { method: "GET", signal: init.signal },
  );
};

/**
 * Approve or reject the request via direct ``fetch`` — bypasses the
 * shared ``request`` helper because 409 carries a structured body
 * (`{error, detail}`) that ``request`` would flatten into ApiError's
 * stringified ``detail``. We need both the slug and the detail to
 * branch on already_decided vs overlap_conflict + surface conflicting
 * dates. Mirror of ``patchServicesMapping`` 409-handling pattern
 * (PR #518) — same rationale, same shape.
 */
interface DecisionEnvelope {
  request: AvailabilityRequestItem;
}

const DATE_REGEX = /\d{4}-\d{2}-\d{2}/g;

function parseDatesFromDetail(detail: string): string[] {
  const matches = detail.match(DATE_REGEX);
  return matches ? Array.from(new Set(matches)) : [];
}

async function decisionFetch(
  url: string,
  body: Record<string, unknown>,
): Promise<AvailabilityRequestItem | AvailabilityConflict> {
  const headers = new Headers();
  headers.set("Content-Type", "application/json");
  applyIdentityHeaders(headers);

  const res = await fetch(url, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
  });

  if (res.status === 409) {
    let parsed: ErrorBody = { error: "http_error", detail: res.statusText };
    try {
      parsed = (await res.json()) as ErrorBody;
    } catch {
      /* non-JSON */
    }
    const slug = parsed.error;
    if (slug !== "already_decided" && slug !== "overlap_conflict") {
      // Unknown 409 — surface as ApiError so the caller's generic
      // error path renders it.
      //
      // DRF-2439: сегодня сервер здесь `details` не присылает — аргумент
      // добавлен, чтобы поле не потерялось молча, когда начнёт. `fetch`
      // написан руками не из-за multipart, а потому что 409 для этой
      // операции — ИСХОД («уже решено», «пересечение»), а не ошибка, и
      // общий помощник бросил бы на нём исключение.
      throw new ApiError(res.status, slug, parsed.detail, parsed.details);
    }
    const detail = parsed.detail || "";
    const fromServer = (parsed.details?.dates as string[] | undefined) ?? undefined;
    return {
      __conflict: true,
      conflict: slug,
      detail,
      dates:
        slug === "overlap_conflict"
          ? // Структурное поле — первым; разбор фразы держится только до
            // выкладки сервера этого листа (см. докстроку типа).
            (fromServer ?? parseDatesFromDetail(detail))
          : undefined,
    };
  }

  if (!res.ok) {
    let parsed: ErrorBody = { error: "http_error", detail: res.statusText };
    try {
      parsed = (await res.json()) as ErrorBody;
    } catch {
      /* non-JSON 5xx */
    }
    // DRF-2439: та же причина, что у 409 выше — эта функция живёт мимо
    // помощника целиком, поэтому и второй её выход поле доносит.
    throw new ApiError(res.status, parsed.error, parsed.detail, parsed.details);
  }
  const envelope = (await res.json()) as DecisionEnvelope;
  return envelope.request;
}

export const approveAvailabilityRequest = (
  requestId: string,
): Promise<AvailabilityRequestItem | AvailabilityConflict> =>
  decisionFetch(
    `/api/v1/admin/availability-requests/${requestId}/approve/`,
    {},
  );

export const rejectAvailabilityRequest = (
  requestId: string,
  rejection_reason: string,
): Promise<AvailabilityRequestItem | AvailabilityConflict> =>
  decisionFetch(`/api/v1/admin/availability-requests/${requestId}/reject/`, {
    rejection_reason,
  });

// --- Staff access codes (DRF-1061 block 2.4) -----------------------------
//
// `POST /api/v1/admin/staff/invite/` — apps/admin_api/views_staff_invite.py.
//
// This is NOT `masters/invite/`, and the distinction is the whole point of
// the endpoint existing separately:
//
//   masters/invite/   CREATES a catalog master — a person who is not in the
//                     salon yet, with services, a card, a profile.
//   staff/invite/     GRANTS ACCESS to a person who already exists — a
//                     TenantStaff row, or a link from an existing catalog
//                     master to their MAX account.
//
// Before this client existed the only way to make an employee was a
// management command on the pilot host, i.e. somebody with SSH.

/** Roles an access code can grant. Mirrors `StaffInvite.Role`. */
export type StaffInviteRole = "owner" | "admin" | "receptionist" | "master";

export interface StaffInvitePayload {
  role: StaffInviteRole;
  /** Required for `role: "master"` — the EXISTING catalog row to link. */
  master_id?: string;
  /** Free-form label for the issuer's own records. Server caps at 200. */
  note?: string;
}

export interface StaffInviteResponse {
  invite_id: string;
  role: StaffInviteRole;
  /** Plaintext, formatted `AYLA-XXXX`. Returned exactly once — see below. */
  code: string;
  expires_at: string;
  /**
   * The server says this out loud rather than leaving it to be inferred:
   * only the code's hash is stored, so nothing — not this client, not the
   * admin API, not the database — can produce it again. A UI that treats
   * the code as re-readable is wrong, and the field exists so it cannot
   * claim it was not told.
   */
  code_is_shown_once: boolean;
  /**
   * `https://max.ru/<salon bot>?start=inv_<code>` — the code in a form
   * that can be pasted instead of read aloud (DRF-1505).
   *
   * Same credential, same single use, same expiry. Opening it starts the
   * salon bot with the code as its `?start=` payload, which the handler
   * has read since DRF-1061 — nothing new happens on redemption, the
   * typing is simply gone.
   *
   * **The link IS the code.** It is shown once, beside the code, under
   * the same warning, and whoever opens it redeems it.
   *
   * Empty when the deployment has no salon bot with a Mini App name; the
   * code itself is unaffected and still works when typed.
   */
  invite_link: string;
}

export const issueStaffInvite = (
  payload: StaffInvitePayload,
): Promise<StaffInviteResponse> =>
  request("/api/v1/admin/staff/invite/", {
    method: "POST",
    body: JSON.stringify(payload),
  });

// --- /api/v1/admin/staff/invites/ ---------------------------------------
//
// DRF-2275. Codes already issued: list with a status, cancel, resend.
// Owner AND admin — whoever issues codes manages them. An owner code is
// the owner's alone: the server answers 403 to an admin acting on one.
// The list never carries the code — only its hash exists; «Отправить
// заново» issues a NEW code, returned once in the `staff/invite/` shape.

export type StaffInviteStatus = "pending" | "accepted" | "expired" | "cancelled";

export interface StaffInviteRow {
  id: string;
  role: StaffInviteRole;
  status: StaffInviteStatus;
  /** The issuer's own label, written at issue time. May be empty. */
  note: string;
  /** Catalog name of the card a master code links to; null otherwise. */
  master_name: string | null;
  created_at: string;
  expires_at: string;
  used_at: string | null;
  revoked_at: string | null;
}

export interface StaffInvitesResponse {
  items: StaffInviteRow[];
  total_count: number;
  truncated: boolean;
}

export const listStaffInvites = (
  init: { signal?: AbortSignal } = {},
): Promise<StaffInvitesResponse> =>
  request("/api/v1/admin/staff/invites/", { method: "GET", signal: init.signal });

export const cancelStaffInvite = (
  inviteId: string,
): Promise<{ changed: boolean; status: "cancelled" }> =>
  request(`/api/v1/admin/staff/invites/${encodeURIComponent(inviteId)}/cancel/`, {
    method: "POST",
    body: "{}",
  });

export const resendStaffInvite = (
  inviteId: string,
): Promise<StaffInviteResponse & { resent_from: string }> =>
  request(`/api/v1/admin/staff/invites/${encodeURIComponent(inviteId)}/resend/`, {
    method: "POST",
    body: "{}",
  });

// --- /api/v1/admin/staff/ (roster) ---------------------------------------
//
// The list of people, which nothing produced before. Access could be
// granted and revoked; who held it was unreadable outside psql.
//
// One entry per PERSON, never per role. Roles are additive and split over
// two tables (ADR-0008), so the owner who is also a master is one row with
// two roles — the backend does that merge; this client must not undo it by
// flattening `roles` to `roles[0]`.
//
// Owner-only: the endpoint answers 403 to an admin. The nav entry is
// hidden for non-owners, and the backend re-checks — the hidden button is
// convenience, the 403 is the gate.

/** How a person came by one role. */
export type RoleSource = "access_code" | "master_invite" | "direct";

/**
 * What a grant is doing right now.
 *
 * Three values, not a boolean, because a boolean made two unlike things
 * share one label. A master invited yesterday who has not opened the bot
 * is not active — but «доступ отозван» is a lie about somebody nobody has
 * taken anything from, and it points the owner at the wrong next move
 * (resend the invite, not investigate a revoke).
 *
 * `pending` is reachable only for `master`. An unredeemed admin code
 * writes no row at all, so that person is absent from the roster rather
 * than pending in it.
 */
/**
 * `ayla_unlinked` (DRF-1540) is the one state that is OUR fault, not the
 * salon's: the master's row carries no canonical `ayla_user_id`, so she
 * would be sold to clients while no booking notification could ever
 * reach her. She is taken off the storefront and the owner is told why —
 * a silent failure traded for a visible one. It is not `revoked`,
 * because nobody revoked anything and there is nothing for the owner to
 * un-revoke.
 *
 * `profile_incomplete` (DRF-1521) is the salon's half of what used to be
 * `revoked`: a master who accepted the invite and stopped halfway. Nobody
 * revoked anything here either — the owner's next move is to nudge the
 * master, not to look for who took the access away. It is unreachable on
 * live data until DRF-1521 пп. 4-6 land; the word exists first so the
 * screen is not the last place to learn about it.
 *
 * `schedule_unconfirmed` (§83) is the third condition of readiness: the
 * salon owner has not vouched for this master's current working hours, or
 * they changed after she did. Not `revoked` and not our fault either —
 * the owner's next move is to open the master's card and press
 * «Расписание верно». It appears only while the backend flag
 * `MASTER_SCHEDULE_CONFIRMATION_REQUIRED` is on; the word exists first so
 * the screen is not the last place to learn about it.
 *
 * `catalog_unlinked` is ours in the same way `ayla_unlinked` is, and for
 * a different missing thing: the row carries no `catalog_specialist_id`,
 * so the catalog does not know her at all. She would be sold and then
 * every booking path would raise on the first read of her identity. The
 * owner cannot fix it and neither can the master — only provisioning /
 * sync writes that column, and the invite path never does. Distinct copy
 * from `ayla_unlinked` on purpose: the next move is the same (come to
 * us), but support has to know WHICH identity is missing.
 *
 * The backend grows this union in `apps/catalog/master_state.py`
 * (`SaleBlock`). A new member must be added to `STATE_SUFFIX`,
 * `STATE_CHIP_CLASS` and `STATE_REVOCABLE` in `AdminPeopleScreen.tsx` —
 * all three are exhaustive `Record<RoleState, …>`, so the type checker
 * refuses a half-done addition rather than rendering an empty chip. (The
 * previous wording named only the first two; the third is the one that
 * decides whether a button appears, which is the worst one to forget.)
 *
 * WARNING — this union is a HAND-MAINTAINED MIRROR of the Python
 * `Literal`, and nothing checks the two against each other. The records
 * below are exhaustive against THIS union, not against the backend: add
 * a member there and omit it here and `tsc` stays green while the screen
 * receives a state it has no word for. That they have matched so far is
 * a habit, not a guarantee.
 */
export type RoleState =
  | "active"
  | "pending"
  | "revoked"
  | "ayla_unlinked"
  | "catalog_unlinked"
  | "profile_incomplete"
  | "schedule_unconfirmed";

export interface StaffRoleGrant {
  role: "owner" | "admin" | "receptionist" | "master";
  /** Per role, not per person — a revoked admin can be a live master. */
  state: RoleState;
  /** Derived from `state`; kept for readers that only want the boolean. */
  active: boolean;
  source: RoleSource;
  /** ISO 8601, or null when the catalog sync produced the row and nobody knows. */
  since: string | null;
}

export interface StaffRosterPerson {
  /** `bot:<uuid>` or `master:<uuid>` — stable list key, not a lookup id. */
  id: string;
  bot_user_id: string | null;
  master_id: string | null;
  name: string;
  /** False → this person cannot open the Mini App at all. */
  has_account: boolean;
  /** True while at least one role is live. */
  is_active: boolean;
  /**
   * At most one entry per role name — the backend collapses a role that
   * was revoked and granted again into its current state, so `role` is a
   * safe React key. Never flatten this to `roles[0]`: an owner who is
   * also a master has two entries and dropping one is exactly the
   * blindness this endpoint was built to remove.
   */
  roles: StaffRoleGrant[];
  /**
   * DRF-2274. What `staff/restore/` would give back on this row, computed
   * by the server with the same rule the endpoint applies. The screen must
   * not derive it: a role change closes rows too and they read as
   * «revoked», and a revoked master card looks like one nobody held.
   */
  restorable_roles: RestorableRole[];
}

export interface StaffRosterResponse {
  items: StaffRosterPerson[];
  total_count: number;
  /** True when the 200-person cap dropped rows; `total_count` still counts them. */
  truncated: boolean;
}

export const getStaffRoster = (
  init: { signal?: AbortSignal } = {},
): Promise<StaffRosterResponse> =>
  request("/api/v1/admin/staff/", { method: "GET", signal: init.signal });

// --- /api/v1/admin/staff/role/ -------------------------------------------
//
// DRF-2273. Replaces every active staff role one person holds with `role`.
// OWNER ONLY — the view narrows `require_admin_role` the same way the
// roster does. Never `owner` (403: ownership is handed over separately)
// and never the caller themself (403). The master link is a different
// table and is not touched.

export type ChangeableRole = "admin" | "receptionist";

export interface StaffRoleChangePayload {
  bot_user_id: string;
  role: ChangeableRole;
}

export interface StaffRoleChangeResponse {
  role: ChangeableRole;
  /** The staff roles that were replaced, sorted. */
  previous_roles: string[];
}

export const changeStaffRole = (
  payload: StaffRoleChangePayload,
): Promise<StaffRoleChangeResponse> =>
  request("/api/v1/admin/staff/role/", {
    method: "POST",
    body: JSON.stringify(payload),
  });

// --- /api/v1/admin/staff/restore/ ----------------------------------------
//
// DRF-2274. Gives back the role a person HELD and had revoked — never a new
// one. OWNER ONLY. A staff role is named by `bot_user_id`; the master link
// by `master_id` alone — the server finds who held the card in the revoke
// journal. Restoring what is already back answers `changed: false`.

export type RestorableRole = ChangeableRole | "master";

export interface StaffRestorePayload {
  role: RestorableRole;
  bot_user_id?: string;
  master_id?: string;
}

export interface StaffRestoreResponse {
  changed: boolean;
  role: RestorableRole;
}

export const restoreStaffAccess = (
  payload: StaffRestorePayload,
): Promise<StaffRestoreResponse> =>
  request("/api/v1/admin/staff/restore/", {
    method: "POST",
    body: JSON.stringify(payload),
  });

// --- /api/v1/admin/staff/receptionist/link/ ------------------------------
//
// DRF-2833 (B3, the owner's decision 07.10, variant B). Opens the booking
// desk in the catalog for a person who already holds the receptionist role
// here — the bot role came from a code or «Сменить роль», the catalog half
// did not. OWNER ONLY. The catalog checks the owner again (an admin of
// this salon in the catalog); its refusal is `catalog_admin_link_refused`
// with `details.hint`. `created: false` — the desk was already open.

export interface ReceptionistLinkResponse {
  linked: true;
  created: boolean;
}

export const linkReceptionistDesk = (payload: {
  bot_user_id: string;
}): Promise<ReceptionistLinkResponse> =>
  request("/api/v1/admin/staff/receptionist/link/", {
    method: "POST",
    body: JSON.stringify(payload),
  });

// --- /api/v1/admin/staff/revoke/ -----------------------------------------
//
// The other half of `issueStaffInvite`. The endpoint has existed since
// DRF-1227 with no caller at all: access was grantable from the Mini App
// and removable only from a psql session. DRF-1557 is the caller.
//
// Owner AND admin, unlike the roster above — `require_admin_role` admits
// both and this view does not narrow. The caller must gate on the ROLE,
// never on anything about the person being revoked; a screen that decides
// by lifecycle offers buttons the server refuses.

export interface StaffRevokePayload {
  /**
   * EXACTLY ONE of these two. The server rejects both-or-neither with
   * 400 `bad_request`, so this is a union in the wire contract even
   * though TypeScript cannot express it on an object literal here.
   *
   * `bot_user_id` names the person; `master_id` names a catalog row and
   * the server resolves it to whoever is linked to it. Naming the person
   * is the direct form — the master path exists for surfaces that hold a
   * catalog id and nothing else, which the roster is not: it returns
   * both, and `bot_user_id` is null exactly when there is no account and
   * therefore nothing to take away.
   */
  bot_user_id?: string;
  master_id?: string;
  /** Free-form note, recorded in the audit row. Server caps at 200. */
  reason?: string;
}

export interface StaffRevokeResponse {
  /**
   * False when the person already held nothing. Revoking twice answers
   * 200, not an error — somebody unsure the first attempt landed will
   * try again, and a failure would tell them it did not.
   */
  changed: boolean;
  /** Role slugs actually taken away — empty when `changed` is false. */
  roles_revoked: string[];
  /** True when `CatalogMaster.linked_bot_user` was cleared. */
  master_unlinked: boolean;
}

export const revokeStaffAccess = (
  payload: StaffRevokePayload,
): Promise<StaffRevokeResponse> =>
  request("/api/v1/admin/staff/revoke/", {
    method: "POST",
    body: JSON.stringify(payload),
  });

// ---------------------------------------------------------------------------
// DRF-2115 — очередь handoff для «Сегодня»: сколько ждут человека и как давно.
// Только чтение; «взять»/«закрыть» — в Django-админке (DRF-1488).
// В ответе нет ни клиента, ни текста: задача, статус, возраст, кто взял.
// ---------------------------------------------------------------------------

export interface HandoffQueueRow {
  task_id: string;
  status: "open" | "in_progress" | string;
  age_minutes: number;
  created_at: string;
  claimed: boolean;
  /** Оператор или очередь, взявшие задачу; пусто — никто. */
  addressee: string;
  escalated: boolean;
}

export interface HandoffQueueResponse {
  waiting: number;
  rows: HandoffQueueRow[];
}

export const getHandoffQueue = (
  init: { signal?: AbortSignal } = {},
): Promise<HandoffQueueResponse> =>
  request<HandoffQueueResponse>("/api/v1/admin/handoff-queue/", {
    method: "GET",
    signal: init.signal,
  });

// ─── Готовность салона поимённо (DRF-2117, #1878) ────────────────────────

/** Откуда строка: каталог, зеркало бота или отказ источника целиком. */
export type SalonReadinessOrigin = "catalog" | "mirror" | "source";

export interface SalonReadinessProblem {
  /** У проблем уровня салона и у отказа источника — `{id: null, name: ""}`. */
  master: { id: string | null; name: string };
  code: string;
  /** Формулировка сервера («Анна — не настроен график») — показывается дословно. */
  text: string;
  origin: SalonReadinessOrigin;
}

/**
 * `GET /api/v1/admin/readiness/` — `apps/admin_api/services/salon_readiness.py`.
 * `unknown=true` — «готов» не печатается; при отказе источника
 * `source_problem` заполнен и в `problems` ровно одна строка `origin: "source"`.
 * Форма меняется только аддитивно (ayla-22, 20.09).
 */
export interface SalonReadinessResponse {
  ready: boolean;
  unknown: boolean;
  source_problem: string | null;
  /** ISO 8601 со смещением; всегда непустой. */
  checked_at: string;
  masters_total: number;
  problems: SalonReadinessProblem[];
  limits: string[];
}

export const getSalonReadiness = (
  init: { signal?: AbortSignal } = {},
): Promise<SalonReadinessResponse> =>
  request<SalonReadinessResponse>("/api/v1/admin/readiness/", {
    method: "GET",
    signal: init.signal,
  });


// --- DRF-2119 — раздел «Ayla» для администратора --------------------------
// Зеркалит apps/admin_api/views_assistant.py. Тот же контракт, что у
// мастерской тройки (lib/master-api.ts): история с сервера, вопрос, и
// предложение — НЕ выполненное действие. Отличие одно: `confirm_kind`.
// `"token"` — подтверждение на сервере (`confirm`); `"open"` — сервер
// ничего не делает, `open_url` ведёт в форму Mini App с предзаполнением
// (черновик записи), и запись создаёт человек в форме.

export interface AdminAylaMessage {
  id: string;
  role: string;
  content: string;
  tool: string;
  created_at: string;
}

export interface AdminAylaPendingAction {
  action: string;
  summary: string;
  confirm_label: string;
  token: string;
  expires_in_sec: number;
  confirm_kind: "token" | "open";
  open_url: string;
}

export interface AdminAylaAskResponse {
  answer: string;
  tool: string;
  pending_action: AdminAylaPendingAction | null;
  message_id: string;
}

export interface AdminAylaConfirmResponse {
  answer: string;
  action: string;
  executed: boolean;
  message_id: string;
}

export const getAdminAylaHistory = (limit?: number): Promise<{ messages: AdminAylaMessage[] }> =>
  request(`/api/v1/admin/assistant/history${limit ? `?limit=${limit}` : ""}`, {
    method: "GET",
  });

export const askAdminAyla = (text: string): Promise<AdminAylaAskResponse> =>
  request("/api/v1/admin/assistant/ask", {
    method: "POST",
    body: JSON.stringify({ text }),
  });

export const confirmAdminAylaAction = (token: string): Promise<AdminAylaConfirmResponse> =>
  request("/api/v1/admin/assistant/confirm", {
    method: "POST",
    body: JSON.stringify({ token }),
  });

// --- /api/v1/admin/billing/* — подписка салона (DRF-2988, PR-B3) ---------
//
// Каталог — канон подписки; бот отдаёт его ответ в `data` как есть. Ручки
// открыты и при заморозке: отсюда владелец платит. Отказы — ApiError со
// `code` = слаг бота (`billing_disabled`, `billing_charges_disabled`,
// `billing_subject_not_admin`, `owner_only`, `price_mismatch`, …).

export type SalonSubscriptionStatus = "trial" | "active" | "past_due" | "frozen" | "canceled";

export interface SalonSubscription {
  status: SalonSubscriptionStatus | string;
  tariff: "solo" | "salon" | string;
  trial_ends_at: string | null;
  current_period_end: string | null;
  frozen_at: string | null;
  frozen_reason: string | null;
  cancel_effective_at: string | null;
  pending_tariff: string | null;
  pending_tariff_from: string | null;
  card: { last4: string; brand: string } | null;
  masters_count: number;
  /** Деньги строкой: «150.00» — доплата за мастеров сверх трёх. */
  extra_masters_amount: string;
  /** Деньги строкой: итог за период. */
  price_preview: string;
}

export interface SalonBillingStatus {
  tenant_id: string;
  /** `null` — подписка ещё не открыта (каталог открывает её на первой публикации). */
  subscription: SalonSubscription | null;
}

export interface SalonPayDebtResult {
  payment_id: string;
  invoice_id: string;
  confirmation_url: string | null;
  amount: string;
  status: string;
  subscription_status: string;
}

const billing = <T>(path: string, init: RequestInit): Promise<T> =>
  request<{ data: T }>(`/api/v1/admin/billing/${path}`, init).then((r) => r.data);

export const getSalonBillingStatus = (): Promise<SalonBillingStatus> =>
  billing("status/", { method: "GET" });

export const setupSalonCard = (returnUrl: string): Promise<{ confirmation_url: string }> =>
  billing("card-setup/", { method: "POST", body: JSON.stringify({ return_url: returnUrl }) });

export const paySalonDebt = (returnUrl: string): Promise<SalonPayDebtResult> =>
  billing("pay-debt/", { method: "POST", body: JSON.stringify({ return_url: returnUrl }) });

export const cancelSalonSubscription = (
  idempotencyKey: string,
): Promise<{ status: string; effective_at: string }> =>
  billing("cancel/", {
    method: "POST",
    body: JSON.stringify({ idempotency_key: idempotencyKey }),
  });

/** Переход «Соло» → «Салон» (В-2): цену, которую увидел владелец, сверяет каталог. */
export const convertToSalon = (
  confirmedPrice: string,
  idempotencyKey: string,
): Promise<{ tariff: string; effective_from: string }> =>
  billing("convert-to-salon/", {
    method: "POST",
    body: JSON.stringify({ confirmed_price: confirmedPrice, idempotency_key: idempotencyKey }),
  });
