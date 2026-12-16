/**
 * Root SPA shell — four role surfaces (customer / master / admin /
 * unified admin+master for solo providers and dual-role staff) coexist
 * behind a /api/v1/me boot fetch + role-gated routes.
 *
 * Spec: the admin shell has none — master-management-handoff has no
 * section MM0 (its screens are MM1–MM5), see DRF-2679. Role detection:
 * ADR-0008 + memory
 * `project_solo_provider_universal_ui` (founder decision 2026-05-25 —
 * universal UI with smart defaults; solo provider = self-employed
 * Olga who is owner+admin+master in one tenant, one User row).
 *
 * Boot flow:
 *   1. Splash «Загружаем рабочее место…»
 *   2. GET /api/v1/me → cache MeResponse in state
 *   3. Branch (INCLUSIVE — issue #79):
 *      - has admin role (is_owner / is_admin / is_receptionist) AND
 *        is_master → UnifiedAdminMasterRoutes (tabbed surface giving
 *        access to BOTH /admin/* and /master/* routes; default landing
 *        is the UnifiedLanding chooser, or the last-chosen surface
 *        persisted in DeviceStorage). Covers the solo provider case
 *        (owner+admin+master = one Olga) AND the team admin who also
 *        delivers services.
 *      - has admin role only → AdminRoutes. Владелец и администратор
 *        садятся на /admin/team; ресепшн — на /admin/day, и «Чаты» с
 *        «Настройками» ей не показывают вовсе (DRF-1522, см.
 *        `lib/admin-tabs.ts`). На «Команде» ресепшн видит список, но
 *        каждое owner-only действие выключено — бэкенд перепроверяет на
 *        /deactivate + /reactivate.
 *      - is_master only → /master/dashboard (unchanged from M0..M6).
 *      - is_customer → existing customer routes (unchanged).
 *      - 401 / unmapped → «Доступ не настроен» error screen with
 *        link to open the bot DM.
 *
 * On role boot failure we DO NOT block forever — the error screen
 * gives a retry button + chat link, and the customer fallback routes
 * remain reachable if the backend can't resolve a role at all (Phase
 * 1 single-tenant install where some users haven't DM'd the bot yet).
 */

import type React from "react";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Link,
  Navigate,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";

import { ApiError } from "./lib/api";
import { getMe, type MeResponse } from "./lib/admin-api";
import {
  type SalonChoiceTenant,
  salonChoiceTenantsFrom,
  setSalonChoice,
} from "./lib/salon-choice";
import { adminLandingPath, isAdminTabAllowed } from "./lib/admin-tabs";
import { canOpenSalonPilot } from "./lib/salon-pilot";
import { getStartPayload, parseStartRoute } from "./lib/max-sdk";
import { isCustomerSurfacePath, isStaffSurfacePath } from "./lib/customer-surface";
import { channelIdentity } from "./lib/identity";
import { ErrorBoundary } from "./components/ErrorBoundary";
import { OpenFromMaxScreen } from "./components/OpenFromMaxScreen";
import {
  CabinetReturnBar,
  SurfaceModeContext,
  type SurfaceModeContextValue,
} from "./components/SurfaceSwitch";
import {
  clearLastSurface,
  readLastSurface,
  requestSurfaceChooser,
  useLastSurface,
  useSurfaceChooserRequested,
  writeLastSurface,
  type UnifiedSurface,
} from "./state/surface";
import { BootReloadContext } from "./state/boot";
import { AdminAddPersonScreen } from "./screens/admin/AdminAddPersonScreen";
import { AdminAvailabilityRequestsScreen } from "./screens/admin/AdminAvailabilityRequestsScreen";
import { AdminDeactivationFlowScreen } from "./screens/admin/AdminDeactivationFlowScreen";
import { AdminInternalChatListScreen } from "./screens/admin/AdminInternalChatListScreen";
import { AdminInternalChatThreadScreen } from "./screens/admin/AdminInternalChatThreadScreen";
import { AdminMasterDetailScreen } from "./screens/admin/AdminMasterDetailScreen";
import { AdminBookingDetailScreen } from "./screens/admin/AdminBookingDetailScreen";
import { AdminNewBookingScreen } from "./screens/admin/AdminNewBookingScreen";
import { AdminPeopleScreen } from "./screens/admin/AdminPeopleScreen";
import { AdminInvitesScreen } from "./screens/admin/AdminInvitesScreen";
import { AdminHandoffQueueScreen } from "./screens/admin/AdminHandoffQueueScreen";
import { AdminReadinessScreen } from "./screens/admin/AdminReadinessScreen";
import { AdminSalonDayScreen } from "./screens/admin/AdminSalonDayScreen";
import { AdminSectionDeniedScreen } from "./screens/admin/AdminSectionDeniedScreen";
import { AdminServicesMatrixScreen } from "./screens/admin/AdminServicesMatrixScreen";
import { AdminSettingsPlaceholderScreen } from "./screens/admin/AdminSettingsPlaceholderScreen";
import { SalonBillingScreen } from "./screens/admin/SalonBillingScreen";
import { SalonPlanChangeScreen } from "./screens/admin/SalonPlanChangeScreen";
import { SalonBillingRedirect } from "./components/SalonBillingRedirect";
import { AdminTeamScreen } from "./screens/admin/AdminTeamScreen";
import { SalonPilotAylaScreen } from "./screens/admin/SalonPilotAylaScreen";
import { SalonPilotScheduleMasterScreen } from "./screens/admin/SalonPilotScheduleMasterScreen";
import { SalonPilotScheduleScreen } from "./screens/admin/SalonPilotScheduleScreen";
import { SalonPilotWorkingTimeDayScreen } from "./screens/admin/SalonPilotWorkingTimeDayScreen";
import { SalonPilotWorkingTimeScreen } from "./screens/admin/SalonPilotWorkingTimeScreen";
import { SalonPilotWorkingTimeWeekScreen } from "./screens/admin/SalonPilotWorkingTimeWeekScreen";
import { SalonPilotTodayScreen } from "./screens/admin/SalonPilotTodayScreen";
import { BookingWhenScreen } from "./screens/BookingWhenScreen";
import { CustomerBookingConfirmScreen } from "./screens/CustomerBookingConfirmScreen";
import { CustomerBookingDetailScreen } from "./screens/CustomerBookingDetailScreen";
import { CustomerBookingSuccessScreen } from "./screens/CustomerBookingSuccessScreen";
import { CustomerCatalogScreen } from "./screens/CustomerCatalogScreen";
import { RecommendationCardScreen } from "./screens/RecommendationCardScreen";
import { ExecutionOptionScreen } from "./screens/ExecutionOptionScreen";
import { ProviderChoiceScreen } from "./screens/ProviderChoiceScreen";
import { CustomerMasterDetailScreen } from "./screens/CustomerMasterDetailScreen";
import { CustomerProfileScreen } from "./screens/CustomerProfileScreen";
import { CustomerNotificationSettingsScreen } from "./screens/CustomerNotificationSettingsScreen";
import { CustomerCardsScreen } from "./screens/CustomerCardsScreen";
import { CustomerRecordsScreen } from "./screens/CustomerRecordsScreen";
import { CustomerSlotsScreen } from "./screens/CustomerSlotsScreen";
import { CustomerAylaScreen } from "./screens/CustomerAylaScreen";
import { CustomerWellnessDashboardScreen } from "./screens/CustomerWellnessDashboardScreen";
import { GoalSelectScreen } from "./screens/GoalSelectScreen";
import { PlanLiteScreen } from "./screens/PlanLiteScreen";
import { FeedbackScreen } from "./screens/FeedbackScreen";
import { FoodScannerCaptureScreen } from "./screens/FoodScannerCaptureScreen";
import { FoodScannerDiaryScreen } from "./screens/FoodScannerDiaryScreen";
import { FoodScannerManualScreen } from "./screens/FoodScannerManualScreen";
import { FoodScannerWeekScreen } from "./screens/FoodScannerWeekScreen";
import { FoodScannerProcessingScreen } from "./screens/FoodScannerProcessingScreen";
import { FoodScannerResultScreen } from "./screens/FoodScannerResultScreen";
import { FoodScannerSavedScreen } from "./screens/FoodScannerSavedScreen";
import { FoodScannerDayScreen } from "./screens/FoodScannerDayScreen";
import { FoodScannerFavoritesScreen } from "./screens/FoodScannerFavoritesScreen";
import { HelloScreen } from "./screens/HelloScreen";
import { CustomerEntryScreen } from "./screens/CustomerEntryScreen";
import { RoleNotReadyScreen } from "./screens/RoleNotReadyScreen";
import { MasterCustomersScreen } from "./screens/MasterCustomersScreen";
import { MasterBillingScreen } from "./screens/MasterBillingScreen";
import { MasterDashboardScreen } from "./screens/MasterDashboardScreen";
import { MasterBookingDetailScreen } from "./screens/MasterBookingDetailScreen";
import { MasterNewBookingScreen } from "./screens/MasterNewBookingScreen";
import { MasterInternalChatListScreen } from "./screens/MasterInternalChatListScreen";
import { MasterInternalChatThreadScreen } from "./screens/MasterInternalChatThreadScreen";
import { MasterOnboardingScreen } from "./screens/MasterOnboardingScreen";
import { MasterPickerScreen } from "./screens/MasterPickerScreen";
import { MasterNotificationSettingsScreen } from "./screens/MasterNotificationSettingsScreen";
import { MasterProfileScreen } from "./screens/MasterProfileScreen";
import { MasterReviewsScreen } from "./screens/MasterReviewsScreen";
import { MasterAylaScreen } from "./screens/MasterAylaScreen";
import { MasterScheduleScreen } from "./screens/MasterScheduleScreen";
import { MasterPublicationScreen } from "./screens/MasterPublicationScreen";
import { MasterDirectionsScreen } from "./screens/MasterDirectionsScreen";
import { MasterPlaceScreen } from "./screens/MasterPlaceScreen";
import { MasterServiceSelectScreen } from "./screens/MasterServiceSelectScreen";
import { MasterServicesScreen } from "./screens/MasterServicesScreen";
import { MasterSettingsScreen } from "./screens/MasterSettingsScreen";
import { MasterSetupLandingScreen } from "./screens/MasterSetupLandingScreen";
import { MasterWorkingHoursScreen } from "./screens/MasterWorkingHoursScreen";
import { SoloSetupGate } from "./components/SoloSetupGate";
import { SoloSurfaceContext } from "./hooks/useMasterAvatarItems";
import { RescheduleScreen } from "./screens/RescheduleScreen";
import { ServiceDetailScreen } from "./screens/ServiceDetailScreen";

type BootStatus = "loading" | "ready" | "error" | "no_role" | "choose_salon";

interface BootState {
  status: BootStatus;
  me: MeResponse | null;
  err: unknown;
  /** DRF-1766: салоны на выбор, когда сервер ответил `salon_choice_required`. */
  salons?: SalonChoiceTenant[];
}

const INITIAL: BootState = { status: "loading", me: null, err: null };

function SplashScreen() {
  return (
    <div className="screen" role="status" aria-live="polite">
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          minHeight: "60vh",
          gap: "var(--s-3)",
        }}
      >
        <div
          className="skeleton"
          style={{ width: 80, height: 80, borderRadius: "50%" }}
        />
        <p style={{ color: "var(--c-text-secondary)" }}>
          Загружаем рабочее место…
        </p>
      </div>
    </div>
  );
}

/**
 * «В каком салоне вы сейчас?» — DRF-1766 (срез 5 DRF-1705). Показывается,
 * когда `/api/v1/me` ответил `409 salon_choice_required`: у этой личности
 * рабочая роль в нескольких салонах, и решение владельца — спросить, а не
 * выбрать за человека. Выбор живёт на сессию и уходит заголовком
 * `X-Salon-Choice` на каждый запрос; сервер принимает его только среди
 * салонов из этого списка.
 */
function SalonChooserScreen({
  salons,
  onChoose,
}: {
  salons: SalonChoiceTenant[];
  onChoose: (slug: string) => void;
}) {
  return (
    <div className="screen">
      <h1 className="screen__title">В каком салоне вы сейчас?</h1>
      <p>
        У вас есть роль в нескольких салонах. Выберите, с каким работать сейчас.
      </p>
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          gap: "var(--s-2)",
          marginTop: "var(--s-4)",
        }}
      >
        {salons.map((t) => (
          <button
            key={t.slug}
            type="button"
            className="btn-primary"
            onClick={() => onChoose(t.slug)}
          >
            {t.name}
          </button>
        ))}
      </div>
    </div>
  );
}

function NoRoleScreen({ onRetry }: { onRetry: () => void }) {
  return (
    <div className="screen">
      <h1 className="screen__title">Доступ не настроен</h1>
      <p>
        Кажется, эта учётная запись пока не привязана к салону. Откройте чат с
        ботом, чтобы зарегистрироваться, и попробуйте снова.
      </p>
      <div
        style={{ display: "flex", gap: "var(--s-2)", marginTop: "var(--s-4)" }}
      >
        <button type="button" className="btn-secondary" onClick={onRetry}>
          Попробовать снова
        </button>
      </div>
    </div>
  );
}

/**
 * Shared admin route elements — single source of truth consumed by both
 * `AdminRoutes` (single-role admin user) and `UnifiedAdminMasterRoutes`
 * (solo provider / dual-role). PRE_PILOT fix for issue #79: prevents
 * route-list drift where a future PR adding an admin route to one
 * component would silently deny access to the other class of users.
 *
 * React Router v6 supports `<Route>` elements wrapped in a Fragment as
 * children of `<Routes>` — the Routes component flattens nested
 * fragments before matching.
 *
 * Surface tracking (persisting last-chosen `admin` vs `master` for the
 * unified-landing redirect heuristic) is now done at the top of
 * `UnifiedAdminMasterRoutes` via a single `useLocation()` listener
 * keyed off the pathname prefix — see #746. The previous per-route
 * `<UnifiedSurfaceTracker>` mount pattern re-wrote on every SPA
 * back/forward route mount (cheap but redundant) and added JSX noise.
 */
function adminRouteElements(me: MeResponse): React.ReactNode {
  return (
    <>
      {/*
        Пилотная салонная админка — «Сегодня · Расписание · Ayla»
        (DRF-1235, решение владельца 07.09.2026).

        Три адреса стоят РЯДОМ с пятивкладочным мостом, а не вместо
        него: мост — двадцать живых экранов, на которых салон работает
        сегодня, и выключать его владелец не просил. Обе поверхности
        живут параллельно, у каждой своя нижняя панель и своё правило
        доступа.

        Страж — не украшение, и он НЕ повторяет собой гейт ручки.
        `GET /api/v1/admin/day/`, за которым ходит «Сегодня», с DRF-1552
        пускает и ресепшн (`require_admin_or_reception_read`), так что
        403 сам собой её отсюда не выставит. Закрывает её решение о
        поверхности: пилотную админку владелец открыл владельцу и
        администратору, а вопрос, какие салонные сценарии отдать
        ресепшн, отдельный и незакрытый (`docs/OPEN_DECISIONS.md` §35).
        До ответа она не должна попадать сюда даже по прямой ссылке из
        закладок или старого сообщения бота.

        Проверка спрашивает наличие управляющей роли
        (`canOpenSalonPilot`), а не отсутствие приёмной: владелец,
        которому заодно проставили ресепшн, остаётся владельцем.

        Отказ рисует общий `AdminSectionDeniedScreen` — тот же, что на
        «Чатах», «Настройках» и «Услугах». Своего экрана у пилота для
        этого нет намеренно: два отказа с разными словами про одно и то
        же разъезжаются на первой же правке текста.

        Посадка приложения не тронута: `adminLandingPath` по-прежнему
        ведёт на мост. Какая из двух поверхностей встречает человека при
        входе — решение владельца, и принимать его здесь нечем.
      */}
      <Route
        path="/admin/today"
        element={
          canOpenSalonPilot(me) ? (
            <SalonPilotTodayScreen me={me} />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Сегодня" />
          )
        }
      />
      <Route
        path="/admin/schedule"
        element={
          canOpenSalonPilot(me) ? (
            <SalonPilotScheduleScreen me={me} />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Расписание" />
          )
        }
      />
      {/*
        DRF-2933 — день одного мастера из «Расписания» (макет DRF-2854,
        кадр 12). Вложенный экран того же раздела и под тем же стражем.
      */}
      <Route
        path="/admin/schedule/master/:masterId"
        element={
          canOpenSalonPilot(me) ? (
            <SalonPilotScheduleMasterScreen me={me} />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Расписание" />
          )
        }
      />
      {/*
        DRF-2936 — «Рабочее время мастеров» (макет DRF-2865): раздел
        «Расписания», вход — «⋯» в его шапке. Тот же страж, что у тройки:
        правит время мастера владелец или администратор, ресепшн видит
        график в «Расписании» (§141), сюда — отказ.
      */}
      <Route
        path="/admin/working-time"
        element={
          canOpenSalonPilot(me) ? (
            <SalonPilotWorkingTimeScreen />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Рабочее время" />
          )
        }
      />
      <Route
        path="/admin/working-time/:masterId"
        element={
          canOpenSalonPilot(me) ? (
            <SalonPilotWorkingTimeWeekScreen />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Рабочее время" />
          )
        }
      />
      <Route
        path="/admin/working-time/:masterId/:date"
        element={
          canOpenSalonPilot(me) ? (
            <SalonPilotWorkingTimeDayScreen ownerId={me.user.id} />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Рабочее время" />
          )
        }
      />
      <Route
        path="/admin/ayla"
        element={
          canOpenSalonPilot(me) ? (
            <SalonPilotAylaScreen me={me} />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Ayla" />
          )
        }
      />
      {/* DRF-2115 — очередь диалогов, ждущих человека: с карточки «Сегодня». */}
      <Route
        path="/admin/handoff"
        element={
          canOpenSalonPilot(me) ? (
            <AdminHandoffQueueScreen />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Диалоги" />
          )
        }
      />
      {/* DRF-2117 — готовность салона поимённо: с карточки «Сегодня». */}
      <Route
        path="/admin/readiness"
        element={
          canOpenSalonPilot(me) ? (
            <AdminReadinessScreen />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Готовность" />
          )
        }
      />
      {/* Phase 2 — the salon's day. Был первой вкладкой моста; у владельца и
          администратора мост снят (DRF-2115), адрес живёт по прямой ссылке. */}
      <Route path="/admin/day" element={<AdminSalonDayScreen me={me} />} />
      <Route path="/admin/booking/new" element={<AdminNewBookingScreen />} />
      <Route path="/admin/bookings/:id" element={<AdminBookingDetailScreen />} />
      <Route path="/admin/team" element={<AdminTeamScreen me={me} />} />
      {/*
        DRF-1505 — «Добавить человека»: один экран, три адреса.

        Раньше здесь стояли два экрана. Один СОЗДАВАЛ карточку мастера,
        второй ВЫДАВАЛ доступ тому, кто уже заведён, и владелец салона
        должен был выбрать между ними до того, как что-то сделает —
        зная то, чего он знать не обязан. Экран теперь один, а вопрос
        задаётся на нём (решение владельца §25 п.4 от 05.09.2026).

        Прежние адреса оставлены и выбирают ветку: они лежат в
        рунбуках, в `docs/screens/admin-surface-spec.md` и в чужих
        экранах, и ломать их ради переезда незачем.

        `key` у каждого элемента — не украшение. Три маршрута рисуют ОДИН
        тип компонента на одном и том же месте дерева, поэтому переход
        между ними React считает обновлением пропов, а не новым экраном:
        инициализатор `useState` не перезапускается, и `initialTrack`
        приезжает новый, а ветка остаётся прежняя. Сегодня по этим
        адресам никто друг к другу не переходит, но ловушка сработала бы
        молча — экран открылся бы «не тем».
      */}
      <Route
        path="/admin/team/add"
        element={<AdminAddPersonScreen key="add-person" me={me} />}
      />
      <Route
        path="/admin/team/invite"
        element={
          <AdminAddPersonScreen
            key="add-person-master"
            me={me}
            initialTrack="new-master"
          />
        }
      />
      <Route
        path="/admin/team/access"
        element={
          <AdminAddPersonScreen
            key="add-person-access"
            me={me}
            initialTrack="access-code"
          />
        }
      />
      {/*
        The roster of PEOPLE — every role, both tables (ADR-0008). Owner
        only; the backend answers 403 to anyone else and the screen says
        so rather than rendering an error card.

        Declared before `/admin/team/:masterId`. React Router already
        ranks a static segment above a dynamic one, so `people` could
        never be read as a master id — the placement matches the
        convention the URLconf uses on the backend for the same
        collision, and costs nothing to keep explicit.
      */}
      <Route
        path="/admin/team/people"
        element={<AdminPeopleScreen me={me} />}
      />
      {/* DRF-2275 — issued access codes. Owner and admin; see the screen. */}
      <Route
        path="/admin/team/invites"
        element={<AdminInvitesScreen me={me} />}
      />
      <Route
        path="/admin/team/:masterId/deactivate"
        element={<AdminDeactivationFlowScreen me={me} />}
      />
      <Route
        path="/admin/team/:masterId"
        element={<AdminMasterDetailScreen me={me} />}
      />
      {/*
        «Услуги» — матрица «мастер × услуга» с правкой и массовым
        применением. У ресепшн вкладку убрали (DRF-1552, решение
        владельца §35 п.1: разрешённого сценария для неё нет), поэтому
        страж стоит и на адресе: ссылка переживает вкладку — в закладке,
        в старом сообщении бота, в `AdminMasterDetailScreen`, который
        уводит сюда с `?master_id=`.
      */}
      <Route
        path="/admin/services"
        element={
          isAdminTabAllowed(me, "services") ? (
            <AdminServicesMatrixScreen me={me} />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Услуги" />
          )
        }
      />
      <Route
        path="/admin/availability-requests"
        element={<AdminAvailabilityRequestsScreen me={me} />}
      />
      {/*
        Master ↔ admin internal chat — admin queue ("Чаты с мастерами").

        Ресепшн сюда не пускают (DRF-1522). Бэкенд и так отвечает 403
        (`require_admin_role`), но экран за 403 показывал баннер поверх
        пустого списка — человек видел ошибку, а не отказ. Страж стоит на
        адресе, потому что вкладку мы убрали, а ссылка остаётся: в старых
        диалогах бота, в закладках, в чужом сообщении.
      */}
      <Route
        path="/admin/internal-chat"
        element={
          isAdminTabAllowed(me, "chats") ? (
            <AdminInternalChatListScreen me={me} />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Чаты" />
          )
        }
      />
      <Route
        path="/admin/internal-chat/threads/:threadId"
        element={
          isAdminTabAllowed(me, "chats") ? (
            <AdminInternalChatThreadScreen me={me} />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Чаты" />
          )
        }
      />
      {/*
        Legacy /admin/chats path (used by AdminTabBar) → redirect to the
        live internal-chat surface. Keeps deep-links from older bot DMs
        working.
      */}
      <Route
        path="/admin/chats"
        element={<Navigate to="/admin/internal-chat" replace />}
      />
      {/*
        «Настройки» — заглушка, и для ресепшн это была заглушка, которую
        она не может ничем заменить: настройки салона правит владелец
        (DRF-1522). Отказ честнее, чем «Скоро здесь будут настройки».
      */}
      <Route
        path="/admin/settings"
        element={
          isAdminTabAllowed(me, "settings") ? (
            <AdminSettingsPlaceholderScreen me={me} />
          ) : (
            <AdminSectionDeniedScreen me={me} section="Настройки" />
          )
        }
      />
      {/*
        DRF-2988 — подписка салона. Без проверки роли на фронте: сервер
        отказывает ресепшн 403, и экран называет, к кому идти. При заморозке
        сюда уводит любая админская дверь (SalonBillingRedirect).
      */}
      <Route path="/admin/billing" element={<SalonBillingScreen me={me} />} />
      <Route path="/admin/billing/salon" element={<SalonPlanChangeScreen me={me} />} />
    </>
  );
}

/**
 * Jump to the screen the launch payload names, once per boot (DRF-1349).
 *
 * MAX carries an `open_app` button's `payload` into `initData` as
 * `start_param`, and `parseStartRoute` turns it into an in-app path.
 * This used to live inside `HelloScreen` — which is mounted only in
 * `CustomerRoutes`. Every other surface has its own catch-all
 * (`/admin/team`, `/master/dashboard`, `/solo/my-day`), so for anyone
 * holding a role the payload was read by nobody: MAX opens the Mini App
 * at `/`, the role cascade picked a route tree, and the tree's catch-all
 * won before anything looked at the payload.
 *
 * That is why it sits here, above the cascade, rather than being
 * repeated per surface. An owner who invites herself as a master boots
 * into `AdminRoutes`, and mounting `/onboarding/master` there without
 * this hook would have been an unreachable route — the same defect one
 * level up.
 *
 * `enabled` gates it on a finished `/me` boot, matching the previous
 * behaviour of only redirecting after auth resolved. It is
 * once-per-session: after the jump the user owns the navigation, and
 * `start_param` does not change for the life of the webview, so
 * re-running it would fight every subsequent `navigate`.
 *
 * DRF-2687 — возвращает `true`, пока переход ещё не сделан, и вызывающий
 * в это время НЕ монтирует ролевое дерево (держит сплэш). Раньше дерево
 * монтировалось на «/» одновременно с переходом, и исход зависел от
 * порядка эффектов: `<Navigate>` catch-all дерева против `navigate`
 * отсюда. В проде побеждал этот хук, под StrictMode (dev) — catch-all.
 * Теперь дерево впервые монтируется уже на целевом адресе, и порядок
 * эффектов ничего не решает. Без payload это один лишний кадр сплэша,
 * неотличимый от загрузки `/me`.
 */
function useStartParamRedirect(enabled: boolean): boolean {
  const navigate = useNavigate();
  const [handled, setHandled] = useState(false);
  useEffect(() => {
    if (!enabled || handled) return;
    const target = parseStartRoute(getStartPayload());
    if (target) navigate(target, { replace: true });
    setHandled(true);
  }, [enabled, handled, navigate]);
  return enabled && !handled;
}

/**
 * The master-invitation onboarding route — mounted on EVERY surface
 * (DRF-1349).
 *
 * It used to live inside `masterRouteElements()`, which made it
 * reachable only for someone the backend already considers a master.
 * That is precisely the person who does not need it. `resolve_role`
 * (`apps/identity/services/role_resolver.py`) reports `is_master` only
 * for a CatalogMaster row that is ACCEPTED **and** linked to the calling
 * BotUser — and accepting the invitation is what this screen exists to
 * do. An invitee is PENDING and unlinked by definition, so `/api/v1/me`
 * returns `is_master: false`, the role cascade drops them onto the
 * customer surface, and the catch-all there renders `HelloScreen`. The
 * invitation died on a route that was never mounted, with no error
 * anywhere: the deeplink effect in `HelloScreen` navigated, the
 * catch-all rendered `HelloScreen` again, and the master saw the
 * greeting instead of the invitation.
 *
 * Mounted on every surface rather than only on the customer one because
 * the invitee's role is not knowable here: an owner adding herself as a
 * master boots into `AdminRoutes`, a returning master into
 * `MasterRoutes`, a solo provider into the unified surface. The screen
 * carries its own authorisation — every step of it goes through
 * `/onboarding/claim` and `/onboarding/accept`, which validate the
 * token against the caller's own MAX session — so mounting it widely
 * grants nothing: without a valid token for *that* BotUser the screen
 * only renders its own error states.
 */
function inviteOnboardingRouteElements(): React.ReactNode {
  return (
    <Route path="/onboarding/master" element={<MasterOnboardingScreen />} />
  );
}

/**
 * Shared master route elements — single source of truth consumed by
 * both `MasterRoutes` (single-role master user) and
 * `UnifiedAdminMasterRoutes` (solo provider / dual-role). See
 * `adminRouteElements` for the rationale.
 */
function masterRouteElements(): React.ReactNode {
  return (
    <>
      {inviteOnboardingRouteElements()}
      <Route path="/master/dashboard" element={<MasterDashboardScreen />} />
      {/* D7 billing — subscription status + card binding (money path) */}
      <Route path="/master/billing" element={<MasterBillingScreen />} />
      <Route path="/master/schedule" element={<MasterScheduleScreen />} />
      {/* DRF-2200 (М-7) — «Рабочий график» мастера салона: тот же экран,
       * только на чтение, с «Запросить изменение» (§83). */}
      <Route
        path="/master/working-hours"
        element={<MasterWorkingHoursScreen />}
      />
      {/* DRF-2156 (М-4) — «Детали записи» по макету DRF-1185: тап по записи
          на «Сегодня» и в «Расписании» ведёт сюда, не в переписки. */}
      <Route
        path="/master/bookings/:id"
        element={<MasterBookingDetailScreen />}
      />
      {/* DRF-2155 (М-3) — «Новая запись» по макету DRF-1184: с «Сегодня»
          («Добавить запись») и из «Расписания» (тап по свободному окну,
          ?date&from&to → «Выбранное окно»). */}
      <Route path="/master/booking/new" element={<MasterNewBookingScreen />} />
      {/* Раздел «Ayla» — диалог мастера с ассистентом (DRF-1180,
          OD-MASTER-IA от 25.08). */}
      <Route path="/master/ayla" element={<MasterAylaScreen />} />
      {/* DRF-1255 (OD-7): прямой переписки мастера с клиентом нет — экраны
          сняты. Адреса могли остаться в старых DM/deeplink'ах: ведём на
          «Сегодня», а не в пустой экран. */}
      <Route path="/master/conversations" element={<Navigate to="/master/dashboard" replace />} />
      <Route path="/master/conversations/:id" element={<Navigate to="/master/dashboard" replace />} />
      <Route path="/master/profile" element={<MasterProfileScreen />} />
      {/* M7 notification settings (Bundle B / item 3) */}
      <Route
        path="/master/settings/notifications"
        element={<MasterNotificationSettingsScreen />}
      />
      {/* M8 minimal — logout-only (full M8 deferred post-pilot) */}
      <Route path="/master/settings" element={<MasterSettingsScreen />} />
      {/* Internal chat «Со студией» (master-admin internal-chat handoff §3) */}
      <Route
        path="/master/internal-chat"
        element={<MasterInternalChatListScreen />}
      />
      <Route
        path="/master/internal-chat/threads/:threadId"
        element={<MasterInternalChatThreadScreen />}
      />
    </>
  );
}

/**
 * Catch-all route redirect with developer-mode logging — issue #748.
 *
 * Previously the catch-all routes (`<Route path="*" element={<Navigate
 * to="/foo" replace />} />`) silently redirected typos / stale deep
 * links with no feedback. A user who pasted `/admin/teem` would land
 * silently on `/admin/team` (or, in the unified surface, possibly on
 * the master dashboard via the auto-restore heuristic) and have no
 * idea why their URL didn't go where they expected.
 *
 * We surface this in dev with a `console.warn` (so future agents
 * notice when they typo a path during testing). In prod we still
 * redirect silently — Mini Apps don't really expose a URL bar to end
 * users, so a transient toast was rejected as unnecessary noise (no
 * imperative-API Snackbar in the codebase; the existing controlled
 * Snackbar requires lifting state into the route component, which is
 * overkill for the redirect-on-mount flow). If users start manually
 * editing URLs in future channels (web sidebar, etc.) we can revisit.
 */
function CatchAllRedirect({ to }: { to: string }) {
  const location = useLocation();
  useEffect(() => {
    if (import.meta.env.DEV) {
      console.warn(
        `[App] Unknown route ${location.pathname} — redirecting to ${to}`,
      );
    }
  }, [location.pathname, to]);
  return <Navigate to={to} replace />;
}

/** Routes for admin / owner / receptionist roles. */
function AdminRoutes({ me }: { me: MeResponse }) {
  return (
    <Routes>
      {adminRouteElements(me)}
      {/* An owner who invites herself as a master boots here, not into
          MasterRoutes — she is not a master until she accepts. Without
          this the catch-all below would swallow her invitation and land
          her on the team screen (DRF-1349). Added on the surface rather
          than inside `adminRouteElements` so the unified surfaces, which
          already mount it via `masterRouteElements`, don't declare it
          twice. */}
      {inviteOnboardingRouteElements()}
      {/*
        Default + unknown. Владелец и администратор — на «Команду», как и
        было. Ресепшн — на «День» (DRF-1522): ростер мастеров, где почти
        все действия от неё скрыты, был последним, что ей нужно утром.
      */}
      <Route
        path="*"
        element={<CatchAllRedirect to={adminLandingPath(me)} />}
      />
    </Routes>
  );
}

/** Routes for the master role (existing M0-M6 surface). */
function MasterRoutes() {
  return (
    <Routes>
      {masterRouteElements()}
      {/* Default + unknown — land on dashboard. */}
      <Route path="*" element={<CatchAllRedirect to="/master/dashboard" />} />
    </Routes>
  );
}

/**
 * Surface chooser for users who hold more than one role (solo provider
 * OR dual-role team member). Big buttons that jump into the respective
 * surface and persist the choice so re-opens land where the user last
 * was.
 *
 * Storage helpers now live in `state/surface.ts` — see the header there
 * for why they had to move out of this module.
 *
 * Memory ref: project_solo_provider_universal_ui — universal UI with
 * smart defaults; tabbed surface keeps cognitive separation between
 * «сейчас я как админ» and «сейчас я как мастер».
 *
 * The third option — «Клиент» — is the fix for the surface the owner
 * could never reach. She is owner+master, so the cascade below always
 * matched an earlier branch and `CustomerRoutes` was effectively
 * dead code for anyone with a role. The chooser is the entry; the
 * «Сменить режим» action (SurfaceSwitch.tsx) is the way back.
 *
 * Solo providers see a single «Моя работа» card instead of the
 * Салон/Мастер split: their surface is already unified (Tau §5.1), so
 * splitting it in the chooser would be a distinction without a
 * difference. They still get «Клиент».
 */
function SurfaceCard({
  icon,
  title,
  subtitle,
  ariaLabel,
  onClick,
}: {
  icon: string;
  title: string;
  subtitle: string;
  ariaLabel: string;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      className="surface-card"
      onClick={onClick}
      aria-label={ariaLabel}
    >
      <span style={{ fontSize: "var(--font-size-300)", fontWeight: 600 }}>
        {icon} {title}
      </span>
      <span
        style={{
          fontSize: "var(--font-size-200)",
          color: "var(--c-text-secondary)",
        }}
      >
        {subtitle}
      </span>
    </button>
  );
}

function UnifiedLanding({ me }: { me: MeResponse }) {
  const navigate = useNavigate();
  const isSolo = me.is_solo_provider === true;
  const pick = useCallback(
    (surface: UnifiedSurface, path: string) => {
      writeLastSurface(surface);
      navigate(path);
    },
    [navigate],
  );

  const userName = me.user.name || "мастер";

  return (
    <div className="screen">
      <h1 className="screen__title">Здравствуйте, {userName}!</h1>
      <p style={{ color: "var(--c-text-secondary)", marginTop: 0 }}>
        У вас несколько режимов — выберите, с чего начать.
      </p>
      <div
        style={{
          display: "flex",
          flexDirection: "column",
          gap: "var(--s-3)",
          marginTop: "var(--s-4)",
        }}
      >
        {isSolo ? (
          <SurfaceCard
            icon="💼"
            title="Моя работа"
            subtitle="День, записи, клиенты, услуги"
            ariaLabel="Перейти к своей работе"
            onClick={() => pick("master", "/solo/my-day")}
          />
        ) : (
          <>
            <SurfaceCard
              icon="🏢"
              title="Салон"
              subtitle="Команда, услуги, запросы графика"
              ariaLabel="Перейти в Салон"
              onClick={() => pick("admin", adminLandingPath(me))}
            />
            <SurfaceCard
              icon="👤"
              title="Мой профиль мастера"
              subtitle="Моё расписание, диалоги, черновики"
              ariaLabel="Открыть профиль мастера"
              onClick={() => pick("master", "/master/dashboard")}
            />
          </>
        )}
        <SurfaceCard
          icon="👤"
          title="Клиент"
          subtitle="Мои записи, услуги, запись к мастеру"
          ariaLabel="Открыть клиентскую часть"
          onClick={() => pick("customer", "/customer/main")}
        />
      </div>
    </div>
  );
}

/**
 * Wrapper that mounts BOTH /admin/* and /master/* route trees in a
 * single top-level <Routes> tree, so deep links to either prefix work
 * for users with overlapping roles (solo provider / dual-role team
 * member). Top-level `/` lands on UnifiedLanding — a manual chooser
 * that respects the persisted last-surface choice.
 *
 * Side-effect: every navigation into /admin/* or /master/* updates the
 * persisted last-surface flag via a single top-level `useLocation()`
 * listener (see #746 — replaces the previous per-route
 * `UnifiedSurfaceTracker` mount, which re-wrote on every SPA
 * back/forward and added JSX noise to every route declaration). The
 * chooser reads this on next open to auto-redirect.
 *
 * Implementation note: we deliberately do NOT delegate to the existing
 * AdminRoutes / MasterRoutes components (which each define their own
 * <Routes> with absolute paths). Nesting two <Routes> roots with
 * absolute paths under <Route path="/foo/*"> is fragile in v6 — the
 * inner Routes match against the URL suffix, so absolute paths like
 * "/admin/team" don't resolve. Instead we re-declare the routes here
 * inline. Each inner element is the SAME screen component (no new
 * screens are introduced), so the route map stays in sync with the
 * single-role surfaces by sharing the underlying screens.
 */
function UnifiedLandingOrRedirect({ me }: { me: MeResponse }) {
  // If we have a persisted last-surface, jump directly into it. Otherwise
  // show the chooser. We do this with a <Navigate> on mount.
  //
  // `"customer"` never reaches this point: the cascade in `App` swaps the
  // whole tree for `CustomerRoutes` before this component is mounted, so
  // the fall-through below (→ chooser) is defensive only.
  const last = readLastSurface();
  if (last === "admin") {
    return <Navigate to={adminLandingPath(me)} replace />;
  }
  if (last === "master") {
    return <Navigate to="/master/dashboard" replace />;
  }
  return <UnifiedLanding me={me} />;
}

function UnifiedAdminMasterRoutes({ me }: { me: MeResponse }) {
  // Top-level surface tracker (#746) — single listener keyed off the
  // pathname prefix. Fires once on each real navigation (vs the
  // previous per-route mount which re-wrote on every back/forward).
  // The landing `/` route deliberately does NOT write — the user
  // hasn't picked a surface yet at that point.
  //
  // Customer paths cannot be tracked here and must not be: this
  // component is only mounted while the caller is in the admin/master
  // tree. Choosing «Клиент» flips the cascade in `App`, which unmounts
  // this whole subtree before any `/customer/*` navigation happens, so
  // the stored `"customer"` can never be overwritten with `"admin"` by
  // the prefix check below.
  //
  // DRF-2818 — с этого листа дерево монтируется и при сохранённом
  // «Клиент»: рабочая кнопка салонного бота привела человека на
  // `/master/*` или `/admin/*`. Это разовое намерение (зеркало DRF-2687),
  // и «Клиент» трекер по-прежнему не затирает — теперь явной проверкой, а
  // не тем, что дерево не смонтировано. Меняет режим только сам человек:
  // «Сменить режим» → выбор.
  const location = useLocation();
  useEffect(() => {
    if (readLastSurface() === "customer") return;
    if (location.pathname.startsWith("/admin/")) {
      writeLastSurface("admin");
    } else if (location.pathname.startsWith("/master/")) {
      writeLastSurface("master");
    }
  }, [location.pathname]);

  return (
    <Routes>
      {/* --- Admin surface ---------------------------------------- */}
      {adminRouteElements(me)}
      {/* --- Master surface --------------------------------------- */}
      {masterRouteElements()}
      {/* --- Landing / fallback ----------------------------------- */}
      <Route path="/" element={<UnifiedLandingOrRedirect me={me} />} />
      <Route path="*" element={<CatchAllRedirect to="/" />} />
    </Routes>
  );
}

/**
 * Solo provider unified surface (Tau §3 → §28/§50, DRF-2127).
 *
 * Activated only when `me.is_solo_provider === true` (W4 PR #760).
 *
 * Bottom bar — ровно три, как у мастерской и салонной поверхности
 * (§28 п.2, решение владельца 05.09; DRF-2127):
 *   📋 Сегодня    → /solo/my-day    MasterDashboardScreen
 *   📅 Расписание → /solo/schedule  MasterScheduleScreen (/solo/bookings — алиас)
 *   ✦ Ayla        → /solo/ayla      MasterAylaScreen (OD-7: диалог с ассистентом)
 *
 * Прежние пять вкладок + лист «Ещё» (Variant B, Tau §3) сняты. Куда ушло:
 *   Клиенты, Услуги, Отзывы, Профиль, Настройки → лист аватара
 *     (`AvatarSheet`, `masterAvatarSheetItems({ surface: "solo" })`);
 *   «Управление салоном» → тот же лист при владельческой роли (DRF-1149);
 *   Доходы (/solo/earnings, экран-заглушка — §33) — в листе не рисуются,
 *     адрес живёт по прямой ссылке; «AI-помощник» (/solo/ai — переписка с
 *     клиентами) снят DRF-1255, адрес ведёт на «Сегодня».
 * /solo/more (старая ссылка из DM) — редирект на /solo/my-day.
 */
const SOLO_NAV_TABS: ReadonlyArray<{
  path: string;
  label: string;
  icon: string;
  ariaLabel: string;
  /** When true, taps toggle the «Ещё» sheet instead of navigating. */
  opensSheet?: boolean;
}> = [
  // DRF-2127 (§28 п.2 / §50): ровно три, те же слова, что у мастерской и
  // салонной панели. Снятое отсюда живёт в листе аватара (`AvatarSheet`,
  // `masterAvatarSheetItems({ surface: "solo" })`): Клиенты, Услуги,
  // Отзывы, Настройки, Профиль, «Управление салоном» при роли; «Доходы» и
  // «Доходы» — только по прямой ссылке (§33); «AI-помощник» снят (DRF-1255).
  { path: "/solo/my-day", label: "Сегодня", icon: "📋", ariaLabel: "Сегодня" },
  {
    path: "/solo/schedule",
    label: "Расписание",
    icon: "📅",
    ariaLabel: "Расписание",
  },
  { path: "/solo/ayla", label: "Ayla", icon: "✦", ariaLabel: "Ayla" },
];

function SoloBottomNav() {
  const location = useLocation();
  return (
    <nav className="solo-tabbar" aria-label="Основная навигация">
      {SOLO_NAV_TABS.map((t) => {
        // «Расписание» подсвечивается и на алиасе /solo/bookings (тот же экран).
        const isActive =
          location.pathname.startsWith(t.path) ||
          (t.path === "/solo/schedule" &&
            location.pathname.startsWith("/solo/bookings"));
        return (
          <Link
            key={t.path}
            to={t.path}
            className={`solo-tabbar__tab${isActive ? " solo-tabbar__tab--active" : ""}`}
            aria-current={isActive ? "page" : undefined}
            aria-label={t.ariaLabel}
          >
            <span className="solo-tabbar__icon" aria-hidden="true">
              {t.icon}
            </span>
            <span className="solo-tabbar__label">{t.label}</span>
          </Link>
        );
      })}
    </nav>
  );
}

/**
 * Empty-state «скоро» placeholder for tabs in the «Ещё» sheet whose
 * underlying screens haven't shipped (Доходы / Отзывы post-pilot).
 * Voice follows Tau §5.4 — frame as a promise, not as «functionality is
 * broken». The slug is rendered as a small debug breadcrumb so QA can
 * repro from a screenshot.
 */
function SoonScreen({ tab, slug }: { tab: string; slug: string }) {
  return (
    <div className="screen soon-screen">
      <span className="soon-screen__icon" aria-hidden="true">
        🌿
      </span>
      <h1 className="soon-screen__title">«{tab}» — скоро</h1>
      <p className="soon-screen__body">
        Этот раздел появится в следующих обновлениях. Пока работаю над тем, что
        уже есть — день, записи, расписание.
      </p>
      <p
        className="soon-screen__body"
        style={{ fontSize: "var(--font-size-100)", opacity: 0.6 }}
      >
        {slug}
      </p>
    </div>
  );
}

/**
 * Lands the user on /solo/my-day for deep-link hits to /solo/more.
 *
 * Round-1 amendment (adversarial Code Reviewer): previously this
 * component called `onOpenSheet()` in a `useEffect` AND returned
 * `<Navigate to="/solo/my-day" replace />` in the same render. That
 * effect-then-Navigate ordering relied on React running the effect
 * before unmount on Navigate — which works in practice but is timing-
 * fragile and `<StrictMode>`-sensitive. We've moved the sheet-open
 * decision into `UnifiedSoloSurface`'s initial state (read from
 * `location.pathname === "/solo/more"` on mount) so this component
 * now just redirects synchronously.
 */
function SoloMoreLanding() {
  return <Navigate to="/solo/my-day" replace />;
}

function UnifiedSoloSurface({ me }: { me: MeResponse }) {
  // DRF-2127: «Управление салоном» в листе аватара — при владельческой
  // роли поверх соло-профиля (правило DRF-1149, прежде жило в листе «Ещё»).
  const soloInfo = useMemo(
    () => ({
      salonAdmin: Boolean(me.is_owner || me.is_admin || me.is_receptionist),
      // DRF-2254: место и услуги ведёт мастер сам, только если каталог не
      // назвал пространство салоном; «не знаю» (null) — как прежде.
      selfService: me.workspace_kind !== "salon",
    }),
    [me],
  );
  // DRF-2254: при "salon" экранов самообслуживания нет — прямая ссылка
  // уводит на «Мой день», а не на отказ каталога «ведёт владелец салона».
  const selfServiceOnly = (screen: React.ReactElement) =>
    soloInfo.selfService ? screen : <Navigate to="/solo/my-day" replace />;
  // Round-1 amendment: read deep-link sheet-open state from the URL
  // on mount. If the user pasted `/solo/more` (e.g. stale bot DM
  // bookmark), the parent renders with `moreOpen=true` immediately —
  // no effect-then-Navigate race in SoloMoreLanding. The Navigate
  // away to /solo/my-day still fires from the route element below;
  // sheet state is already captured here.
  return (
    <SoloSurfaceContext.Provider value={soloInfo}>
      <div className="solo-surface">
        <Routes>
          {/* Default landing — Tau §5.1 specifies «Мой день» as solo home;
           * DRF-1807: пока настройка не закрыта (readiness M2), корень
           * ведёт на экран 01 «всё готово», иначе — «Мой день». */}
          <Route path="/" element={<SoloSetupGate />} />
          <Route path="/solo/setup" element={<MasterSetupLandingScreen />} />
          <Route
            path="/solo/publication"
            element={<MasterPublicationScreen />}
          />
          {/* DRF-1817 — экран 06: рабочие часы на общем контракте /working-hours. */}
          <Route
            path="/solo/working-hours"
            element={<MasterWorkingHoursScreen />}
          />
          {/* DRF-1811 (M19) — экран 05: место работы; всё в каталоге через /service-locations. */}
          <Route path="/solo/place" element={selfServiceOnly(<MasterPlaceScreen />)} />

          {/* Bottom-bar destinations. */}
          <Route path="/solo/my-day" element={<MasterDashboardScreen />} />
          <Route path="/solo/bookings" element={<MasterScheduleScreen />} />
          {/* DRF-2156 (М-4) — «Детали записи»; соло-панель подсвечивает «Расписание» по префиксу /solo/bookings. */}
          <Route
            path="/solo/bookings/:id"
            element={<MasterBookingDetailScreen />}
          />
          {/* DRF-2155 (М-3) — «Новая запись» соло-мастера; тот же экран. */}
          <Route
            path="/solo/booking/new"
            element={<MasterNewBookingScreen />}
          />
          <Route path="/solo/customers" element={<MasterCustomersScreen />} />
          <Route path="/solo/services" element={selfServiceOnly(<MasterServicesScreen />)} />
          {/* DRF-1808 (M16) — экран 02: направления; выбор уходит на экран 03 навигацией, не хранится. */}
          <Route path="/solo/directions" element={selfServiceOnly(<MasterDirectionsScreen />)} />
          {/* DRF-1809 (M17) — экран 03: выбор услуг из каталога по направлению. */}
          <Route
            path="/solo/services/select"
            element={selfServiceOnly(<MasterServiceSelectScreen />)}
          />
          {/* /solo/more — deep-link only; redirects synchronously to
           * /solo/my-day. The parent (`UnifiedSoloSurface`) reads the URL
           * on mount and initialises `moreOpen=true` for this path, so
           * the sheet appears without an effect-ordering race. The bottom
           * bar tap path uses the click handler instead (no navigation). */}
          <Route path="/solo/more" element={<SoloMoreLanding />} />

          {/* «Ещё» sheet destinations. */}
          <Route path="/solo/schedule" element={<MasterScheduleScreen />} />
          <Route
            path="/solo/earnings"
            element={<SoonScreen tab="Доходы" slug="solo-earnings-screen" />}
          />
          <Route path="/solo/reviews" element={<MasterReviewsScreen />} />
          {/* DRF-1255: «AI-помощник» был переписка с клиентами — снят; старый адрес → «Сегодня». */}
          <Route path="/solo/ai" element={<Navigate to="/solo/my-day" replace />} />
          {/* DRF-2127 — «Ayla» тройки: диалог мастера с ассистентом (OD-7), не
            переписка с клиентами. Один экран с /master/ayla; на /solo/*
            MasterTabBar не рисуется — панель одна. */}
          <Route path="/solo/ayla" element={<MasterAylaScreen />} />
          <Route path="/solo/profile" element={<MasterProfileScreen />} />
          <Route path="/solo/settings" element={<MasterSettingsScreen />} />

          {/* Legacy admin/master routes still accessible via deep link.
           * The bot DM might link directly to `/admin/services` or
           * `/master/profile` — those must keep working even though the
           * solo bottom nav doesn't surface them. */}
          {adminRouteElements(me)}
          {masterRouteElements()}

          {/* Catch-all → land on solo home. */}
          <Route path="*" element={<CatchAllRedirect to="/solo/my-day" />} />
        </Routes>
        <SoloBottomNav />
      </div>
    </SoloSurfaceContext.Provider>
  );
}

/** Routes for the customer role (Phase 0c / Phase 4 surface).
 *
 * Одна поверхность для всех, кто на неё пришёл (DRF-1469).
 *
 * До этой правки здесь был проп `goalEntry`, и корень отдавал анкету
 * только одноролевому клиенту. Многоролевому — админу-мастеру,
 * выбравшему «Клиент», — вместо неё показывали приветствие: своей цели
 * у него нет, анкету он получил бы первым же экраном, а выход
 * «Сменить режим» жил только на профиле и в настройках, куда с корня не
 * дойти. Запрет был по делу, лечение — нет: под него попали владелец и
 * вся команда, то есть анкету не видел никто из тех, кто её заказал.
 *
 * Выход теперь стоит на самой поверхности цели, в её закреплённой
 * нижней панели (`SurfaceSwitchExit`), поэтому двух поведений больше
 * нет и держать в голове, кто какую поверхность видит, не нужно.
 *
 * Приём общий с DRF-1349 и DRF-1434 (см. комментарии ниже): то, без
 * чего человек застревает, объявляется там, куда он попадает, а не
 * там, где это было удобно объявить.
 */
export function CustomerRoutes() {
  return (
    <Routes>
      {/*
        DRF-1451 — первый экран клиента. Решение владельца 03.09.2026
        (поправка A-1 к BOT-001, §24): человек, впервые открывший
        мини-приложение, попадает на анкету цели, а не на приветствие.

        Кто «новый» — решает сервер: `CustomerEntryScreen` читает
        `missing` из decision-context и больше ничего. Сбой ручки
        рисует прежний `HelloScreen`, так что вход в приложение от
        необязательной анкеты не зависит.

        Catch-all `*` ниже остаётся на `HelloScreen`: он ловит
        несуществующие адреса, а не первый вход, и лишний
        decision-context на каждой опечатке в ссылке не нужен.
      */}
      <Route path="/" element={<CustomerEntryScreen />} />
      {/*
        DRF-1481 — compatibility aliases старого поколения. Ни один
        продюсер ссылок в этом репозитории (бот, уведомления, скиllы)
        больше не выдаёт адресов вне `/customer/*`, поэтому «deep-links
        from bot DMs» как основание устарело: алиасы остаются страховкой
        для СТАРЫХ внешних ссылок, ушедших наружу ранее (пересланные
        сообщения, закладки, сторонние посты). Внутренние переходы на
        них не ведут — это замерено, а не заявлено (DRF-1485).

        Остались ровно те алиасы, за которыми стоит КАНОНИЧЕСКИЙ экран:
        `/catalog/:serviceId` — тот же `ServiceDetailScreen`, что на
        каноническом адресе. Три экрана прежнего поколения, на которые
        не вело уже ничего, сняты вместе со своими адресами (DRF-1485):
        `/book/confirm`, `/book/success/:bookingId` и `/me`. Алиасами
        они быть не могли — каждый показывал СВОЙ экран, а не
        канонический по старому адресу, так что оставить адрес значило
        бы оставить и экран.

        DRF-1625 — `/catalog` (`CatalogScreen`) снят по тому же
        критерию, под который он подпадал всё это время: канонический
        каталог это `CustomerCatalogScreen` на `/customer/catalog`, а
        `CatalogScreen` был СВОИМ экраном, а не тем же по старому
        адресу. Внутренний вход в него был ровно один — из
        `MyVisitsScreen`, снятого тем же пакетом; продюсеров пути
        `/catalog` в репозитории нет: единственный маршрутный литерал у
        продюсеров — `"open_catalog": "customer/catalog"`
        (`apps/skills/welcome/skill.py:172`), а протухший payload
        `catalog` из старых клавиатур `_ROUTE_MAP` резолвит в
        `/customer/catalog`.

        `/catalog/:serviceId` остаётся: это настоящий псевдоним.
      */}
      <Route path="/catalog/:serviceId" element={<ServiceDetailScreen />} />
      {/*
        §31 (решение владельца 06.09.2026) — `MasterPickerScreen` и
        `BookingWhenScreen` исключены из удаления DRF-1485 и
        КАНОНИЗИРОВАНЫ по адресам `/customer/book/master` и
        `/customer/book/when`. Старые `/book/*` остаются алиасами —
        ровно как сказано в решении, ни один адрес наружу не ломается.

        Каноническая пара идёт ПЕРВОЙ: внутренние переходы ведут только
        на неё (`ServiceDetailScreen`, `MasterPickerScreen`,
        `BookingWhenScreen`), а `/book/master` и `/book/when` ниже
        держат ранее ушедшие наружу ссылки.
      */}
      <Route path="/customer/book/master" element={<MasterPickerScreen />} />
      <Route path="/customer/book/when" element={<BookingWhenScreen />} />
      <Route path="/book/master" element={<MasterPickerScreen />} />
      <Route path="/book/when" element={<BookingWhenScreen />} />
      {/*
        Customer booking flow F1-F5 — Tier 1 Priority 3 Phase B
        (Ayla-first reskin per docs/screens/customer-booking-flow.md).
        F1 reads the real mirror catalog since pilot phase 3.1.
      */}
      {/*
        DRF-1546 — «Главная» это домашний экран (wellness dashboard),
        решение владельца §24.2 + §34: старший канон клиентской
        поверхности — `docs/screens/customer-main-wellness-dashboard.md`,
        и там этот экран объявлен P0 BLOCKER пилота.

        Оба условия снятия гейта из §24.2 выполнены до этой правки:
        настоящие цели подключены (DRF-1476), `weekly_progress` бэкенд
        опускает, а не шлёт нулями. Экран стоял закрытым флагом только
        потому, что его никто не открыл, и человек на «Главной» видел
        список записей.

        Записи никуда не делись — они на `/customer/records` и на своей
        вкладке в нижней навигации.
      */}
      <Route
        path="/customer/main"
        element={<CustomerWellnessDashboardScreen />}
      />
      {/* DRF-2799 — разговор с Ayla внутри Mini App (решение владельца 06.10:
          «диалог продолжается там, где начат»). Сюда ведут обе кнопки блока
          «Продолжить разговор с Ayla» на Главной. */}
      <Route path="/customer/ayla" element={<CustomerAylaScreen />} />
      {/*
        DRF-1190 — the goal surface. Registered by the main window at the
        conversation window's request: the screen is theirs, App.tsx is
        not, and shipping the screen without a route would land an
        unreachable surface — "looks done, does nothing".

        The welcome skill's `open_goal_select` slug resolves here
        (_ROUTE_MAP in lib/max-sdk.ts), so this path is a contract with
        the bot, not just an internal link.
      */}
      <Route path="/customer/goal-select" element={<GoalSelectScreen />} />
      <Route path="/customer/plan" element={<PlanLiteScreen />} />
      {/*
        Совместимый псевдоним того же экрана. Слаги бота
        `open_wellness` и `open_water_add_250` резолвятся сюда
        (`_ROUTE_MAP` в lib/max-sdk.ts), то есть это договор с ботом, а
        не внутренняя ссылка — удалять его нельзя, пока живы ссылки.
      */}
      <Route
        path="/customer/wellness"
        element={<CustomerWellnessDashboardScreen />}
      />
      {/* Карточка C04 «направление + почему» (DRF-1769): свой адрес,
          потому что у записи есть id и ссылка из чата ведёт именно на
          неё. Исполнение живёт в каталоге, и «Подобрать вариант»
          отсюда ведёт туда одним тапом. */}
      <Route
        path="/customer/recommendation/:recommendationId"
        element={<RecommendationCardScreen />}
      />
      {/* Один поток записи C05 по макету DRF-1320 (DRF-2178, этап 1 из 4):
          способ исполнения → выбор специалиста. Время и «Проверь запись»
          пока прежние экраны — радиус этапа ограничен намеренно. */}
      <Route path="/customer/booking/option" element={<ExecutionOptionScreen />} />
      <Route path="/customer/booking/provider" element={<ProviderChoiceScreen />} />
      <Route path="/customer/catalog" element={<CustomerCatalogScreen />} />
      {/*
        DRF-1481 — канонический адрес общей карточки услуги. Тот же
        `ServiceDetailScreen`, что на алиасе `/catalog/:serviceId`
        выше: карточка — общий узел трёх входов (оба каталога и подборы
        wellness), а не экран старого поколения, поэтому она
        канонизирована, а не удалена.
      */}
      <Route
        path="/customer/catalog/:serviceId"
        element={<ServiceDetailScreen />}
      />
      <Route
        path="/customer/masters/:masterId"
        element={<CustomerMasterDetailScreen />}
      />
      <Route
        path="/customer/masters/:masterId/slots"
        element={<CustomerSlotsScreen />}
      />
      <Route
        path="/customer/booking/confirm"
        element={<CustomerBookingConfirmScreen />}
      />
      <Route
        path="/customer/booking/success/:bookingId"
        element={<CustomerBookingSuccessScreen />}
      />
      {/* Tier 1 Priority 5 Phase B — customer records (Tau R1-R6).
          Канонические адреса. От легаси-`/my-visits` остался только
          псевдоним экрана переноса — см. комментарий ниже (DRF-1625). */}
      <Route path="/customer/records" element={<CustomerRecordsScreen />} />
      <Route
        path="/customer/records/:bookingId"
        element={<CustomerBookingDetailScreen />}
      />
      {/*
        DRF-1481 — канонический адрес переноса записи. `RescheduleScreen`
        — единственный экран переноса, общий для обеих карточек; до
        уборки он жил только по legacy-адресу. Старый маршрут ниже
        остаётся compatibility-алиасом на тот же компонент.
      */}
      <Route
        path="/customer/records/:bookingId/reschedule"
        element={<RescheduleScreen />}
      />
      {/*
        DRF-1625 — от старого пространства имён `/my-visits` остался
        ровно один адрес, и он настоящий псевдоним: тот же
        `RescheduleScreen`, что на каноническом
        `/customer/records/:bookingId/reschedule` выше.

        `/my-visits` (`MyVisitsScreen`) и `/my-visits/:bookingId`
        (`MyVisitDetailScreen`) сняты вместе со своими экранами. Они
        подпадали под критерий DRF-1485, записанный у алиасов выше:
        каждый показывал СВОЙ экран, а не канонический по старому
        адресу, — то есть оставить адрес значило бы оставить и
        поверхность прежнего поколения, беднее канонической
        (`MyVisitDetailScreen` не рисовал ни оплату, ни оценку).

        Внешних ссылок на них нет, и это замерено, а не предположено:
        ни один продюсер ссылок в репозитории никогда не выдавал пути
        `/my-visits` — `git log -S` по `apps/skills`, `apps/orchestrator`,
        `apps/channels`, `apps/notifications`, `apps/booking`,
        `apps/miniapp_api`, `config` находит ровно один коммит, и тот
        добавляет строку докстринга. Клавиатуры, ушедшие в историю чата
        раньше, несут не URL, а payload (`open_visits`, `route=visits`),
        и `_ROUTE_MAP` в `lib/max-sdk.ts` резолвит его сегодня в
        `/customer/records`.

        Сторож: `App.legacyRoutes.test.ts` — легаси-адрес имеет право
        существовать только как псевдоним канонического экрана.
      */}
      <Route
        path="/my-visits/:bookingId/reschedule"
        element={<RescheduleScreen />}
      />
      {/* Tier 1 Priority 6 Phase B — customer profile tab (Tau R1-R6,
          deferred Variant 3 per tech-lead 2026-06-01). Единственный
          профиль клиента: легаси-`/me` (`ProfileScreen`) снят вместе с
          экраном (DRF-1485) — алиасом он быть не мог, потому что
          показывал ДРУГОЙ экран, а не тот же по другому адресу. */}
      <Route path="/customer/profile" element={<CustomerProfileScreen />} />
      <Route
        path="/customer/notification-settings"
        element={<CustomerNotificationSettingsScreen />}
      />
      <Route path="/customer/cards" element={<CustomerCardsScreen />} />
      {/* Tier 1 Priority 7 Phase B — food scanner (Tau F1-F4 wizard +
          /дневник + manual fallback). Stubs with guardProd until W4
          ships miniapp_api proxy endpoints. */}
      <Route
        path="/customer/food-scanner/capture"
        element={<FoodScannerCaptureScreen />}
      />
      <Route
        path="/customer/food-scanner/processing"
        element={<FoodScannerProcessingScreen />}
      />
      <Route
        path="/customer/food-scanner/result"
        element={<FoodScannerResultScreen />}
      />
      <Route
        path="/customer/food-scanner/saved"
        element={<FoodScannerSavedScreen />}
      />
      <Route
        path="/customer/food-scanner/diary"
        element={<FoodScannerDiaryScreen />}
      />
      <Route
        path="/customer/food-scanner/favorites"
        element={<FoodScannerFavoritesScreen />}
      />
      <Route
        path="/customer/food-scanner/manual"
        element={<FoodScannerManualScreen />}
      />
      {/* DRF-2099 — дневник за неделю и записи одного дня (только чтение). */}
      <Route
        path="/customer/food-scanner/week"
        element={<FoodScannerWeekScreen />}
      />
      <Route
        path="/customer/food-scanner/day/:date"
        element={<FoodScannerDayScreen />}
      />
      <Route path="/feedback/:bookingId" element={<FeedbackScreen />} />
      {/* DRF-1349 — the surface an invited master actually boots into.
          `/api/v1/me` returns is_master=false until the invitation is
          ACCEPTED and linked, so this is where the invite button lands.
          Before it was mounted here the `*` route below matched instead
          and rendered HelloScreen, which is how the invitation vanished
          into the greeting screen with no error anywhere. */}
      {inviteOnboardingRouteElements()}
      {/*
        DRF-1434 — роль ещё не выдана, но человек уже на /master/* или
        /admin/*. Раньше эти адреса доедал `*` ниже и рисовал
        `HelloScreen`: мастер, только что принявший приглашение и
        отправленный на `/master/dashboard`, получал клиентское
        приветствие внутри бота для мастеров, без единого признака
        ошибки. Объявлены ДО `*`, чтобы забрать префикс у него.

        Это страховка, а не основной путь: основной — `useReloadMe()`
        в `MasterOnboardingScreen`, после которого `/me` отдаёт
        `is_master: true` и монтируется `MasterRoutes`. Экран ниже
        виден, только если роль действительно не пришла.
      */}
      <Route
        path="/master/*"
        element={<RoleNotReadyScreen surface="master" />}
      />
      <Route path="/admin/*" element={<RoleNotReadyScreen surface="admin" />} />
      <Route path="*" element={<HelloScreen />} />
    </Routes>
  );
}

/**
 * Fallback when /api/v1/me fails with a non-auth error — keep the
 * customer surface reachable so a partial outage doesn't lock users
 * out of catalog browsing. The error banner sits on top of the
 * customer routes via a wrapper.
 */
function CustomerFallbackWithBanner({ onRetry }: { onRetry: () => void }) {
  const location = useLocation();
  // Banner shows only on the root page so customers browsing don't
  // see a perpetual error toast.
  const showBanner = location.pathname === "/";
  return (
    <>
      {showBanner && (
        <div
          className="callout callout--danger"
          role="alert"
          style={{ margin: "var(--s-2) var(--s-3)" }}
        >
          <p style={{ margin: 0 }}>Не получилось загрузить профиль. </p>
          <button
            type="button"
            className="btn-secondary"
            style={{ marginTop: "var(--s-2)" }}
            onClick={onRetry}
          >
            Попробовать снова
          </button>
        </div>
      )}
      <CustomerRoutes />
    </>
  );
}

/**
 * DRF-1893 — без initData Mini App не стартует: ни `/api/v1/me`, ни одного
 * дерева маршрутов. Решение владельца (раздел U): пустой initData — отказ
 * транспорта, а не анонимный клиент; экран один на всех входах.
 * Определение пустоты — одно, в `lib/identity.ts`.
 */
export function App() {
  const [identity] = useState(() => channelIdentity());
  if (identity === "no_init_data") return <OpenFromMaxScreen />;
  // DRF-2198: одна граница ошибок на приложение — `AppShell` ниже отдаёт
  // ровно одно дерево маршрутов (мастер / соло / админ / клиент), и четыре
  // одинаковые обёртки были бы четырьмя местами, где можно забыть. Любое
  // исключение рендера даёт состояние с повтором, а не белый экран
  // (инцидент 20.09, #1918). Возврат в MAX при отказе транспорта проверяется
  // выше — граница его не перехватывает.
  return (
    <ErrorBoundary>
      <AppShell />
    </ErrorBoundary>
  );
}

function AppShell() {
  const [boot, setBoot] = useState<BootState>(INITIAL);
  // Surface choice drives the cascade below, so it has to be reactive —
  // a bare localStorage read wouldn't re-render when the user picks
  // «Клиент» or taps «Сменить режим». See state/surface.ts.
  const surfacePref = useLastSurface();
  const chooserRequested = useSurfaceChooserRequested();
  const navigate = useNavigate();

  const requestChooser = useCallback(() => {
    clearLastSurface();
    requestSurfaceChooser();
    // Keep the URL honest — the chooser is rendered above every route
    // tree, and leaving a stale `/customer/profile` in the address bar
    // would send the user back into the surface they just left if they
    // reloaded mid-choice.
    navigate("/");
  }, [navigate]);

  // Value handed to leaf screens through SurfaceModeContext. `canSwitch`
  // is what keeps «Сменить режим» invisible to a single-role person:
  // a receptionist has one surface and a control offering to leave it
  // would be noise she cannot act on.
  const surfaceMode = useMemo<SurfaceModeContextValue>(
    () => ({
      canSwitch:
        boot.status === "ready" &&
        boot.me != null &&
        [
          Boolean(
            boot.me.is_owner || boot.me.is_admin || boot.me.is_receptionist,
          ),
          Boolean(boot.me.is_master),
        ].filter(Boolean).length > 1,
      requestChooser,
    }),
    [boot.status, boot.me, requestChooser],
  );

  const loadMe = useCallback(async () => {
    setBoot({ status: "loading", me: null, err: null });
    try {
      const me = await getMe();
      setBoot({ status: "ready", me, err: null });
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) {
        // user_not_registered — first-time visitor who hasn't DM'd
        // the bot. Surface the «Доступ не настроен» onboarding hint.
        setBoot({ status: "no_role", me: null, err: e });
        return;
      }
      const salons = salonChoiceTenantsFrom(e);
      if (salons) {
        // DRF-1766: several salons — ask, then boot again with the choice.
        setSalonChoice(null);
        setBoot({ status: "choose_salon", me: null, err: e, salons });
        return;
      }
      // Any other failure — log and fall back to customer surface
      // with a retry banner. This keeps single-tenant Phase 0 demos
      // resilient when the /me endpoint can't be reached.
      setBoot({ status: "error", me: null, err: e });
    }
  }, []);

  useEffect(() => {
    void loadMe();
  }, [loadMe]);

  const startRedirectPending = useStartParamRedirect(boot.status === "ready");

  // Round-1 FOLLOW_UP cleanup (#79): when the resolved role pattern
  // leaves nothing to choose between, drop any stale
  // unified-last-surface key. Prevents a dead key from lingering after
  // a role revocation (e.g. owner who was demoted to master-only and
  // had previously chosen the admin surface). Without this, a
  // team-mode visit that wrote `max:unified_last_surface=admin` would
  // leak through to a later single-role session as an orphan key.
  //
  // Amended for the customer surface: `"customer"` is meaningful for
  // ANY multi-role caller, solo providers included — they reach it
  // through «Сменить режим» rather than through the auto-shown chooser.
  // Wiping it here would have bounced the owner straight back into the
  // admin surface on her next open, which is the exact bug this branch
  // is fixing. `"admin"` / `"master"` stay solo-dead-weight as before:
  // the solo surface never reads them.
  useEffect(() => {
    if (boot.status !== "ready" || !boot.me) return;
    const hasAdmin =
      boot.me.is_owner || boot.me.is_admin || boot.me.is_receptionist;
    const hasMaster = boot.me.is_master;
    const isSolo = boot.me.is_solo_provider === true;
    const multiRole = hasAdmin && hasMaster;
    const stored = readLastSurface();
    if (stored === null) return;
    const meaningful = multiRole && (stored === "customer" || !isSolo);
    if (!meaningful) clearLastSurface();
  }, [boot.status, boot.me]);

  // DRF-1434 — the boot answer is cached for the life of the webview,
  // which is right for a role that cannot change mid-session and wrong
  // for the one that can: accepting a master invitation flips
  // `is_master` server-side while this component still holds the old
  // `false`. Screens that cause such a change call `useReloadMe()` (see
  // state/boot.ts); everything else never touches it.
  const reloadMe = useCallback(() => {
    void loadMe();
  }, [loadMe]);

  const body = (() => {
    if (boot.status === "loading") return <SplashScreen />;
    if (boot.status === "no_role") {
      return <NoRoleScreen onRetry={() => void loadMe()} />;
    }
    if (boot.status === "choose_salon" && boot.salons) {
      return (
        <SalonChooserScreen
          salons={boot.salons}
          onChoose={(slug) => {
            setSalonChoice(slug);
            void loadMe();
          }}
        />
      );
    }

    if (boot.status === "ready" && boot.me) {
      // DRF-2687 — ролевое дерево не монтируется, пока не выполнен переход
      // по payload кнопки (см. `useStartParamRedirect`).
      if (startRedirectPending) return <SplashScreen />;
      return (
        <SurfaceModeContext.Provider value={surfaceMode}>
          <RoleSurface
            me={boot.me}
            surfacePref={surfacePref}
            chooserRequested={chooserRequested}
          />
        </SurfaceModeContext.Provider>
      );
    }

    // Network / 5xx — customer fallback with a retry banner.
    return <CustomerFallbackWithBanner onRetry={() => void loadMe()} />;
  })();

  return (
    <BootReloadContext.Provider value={reloadMe}>
      {/* DRF-2988: заморозка и «нужен тариф Салон» — на экран, где их снимают. */}
      <SalonBillingRedirect />
      {body}
    </BootReloadContext.Provider>
  );
}

/**
 * The routing cascade for a booted user. Split out of `App` so the
 * surface-mode provider can wrap it once instead of at every early
 * return.
 */
function RoleSurface({
  me,
  surfacePref,
  chooserRequested,
}: {
  me: MeResponse;
  surfacePref: UnifiedSurface | null;
  chooserRequested: boolean;
}) {
  const hasAdmin = me.is_owner || me.is_admin || me.is_receptionist;
  const hasMaster = me.is_master;
  const location = useLocation();
  // Solo provider hint from W4 (`is_solo_provider(tenant)`) per Tau
  // §3.1 — true only when the tenant has exactly one distinct active
  // person. Missing field → false (graceful fallback for older
  // backends that haven't shipped #760 yet).
  const isSolo = me.is_solo_provider === true;
  // Routing cascade — Tau §5 + memory project_solo_provider_universal_ui.
  //
  //   1. Solo provider WITH master link → 8-tab unified solo surface.
  //      Skips the chooser entirely; Olga lands on /solo/my-day.
  //      Covers her full triple-role (owner+admin+master) — the solo
  //      surface reuses master-flavored screens (My day / Bookings /
  //      Schedule / AI all read /master/* endpoints), so a master
  //      link is required for the surface to be functional.
  //
  //      Round-1 amendment (adversarial Code Reviewer): edge case —
  //      a newly bootstrapped solo tenant where the owner created
  //      themselves but hasn't been added as a master yet (solo=true,
  //      admin=true, master=false). Mounting `UnifiedSoloSurface` for
  //      that user would paint a 8-tab nav whose master-screen tabs
  //      can't load any data. We narrow the guard to require
  //      `hasMaster` so that case falls through to the existing
  //      `hasAdmin → AdminRoutes` branch — they get the admin team
  //      screen and can add themselves as a master to bootstrap.
  //
  //   2. Team dual-role (NOT solo, has both admin AND master) →
  //      existing chooser surface from PR #753. Татьяна owner+master
  //      with junior masters under her keeps the «Салон»/«Мой
  //      профиль мастера» split.
  //   3-5. Single-role cascade unchanged.
  //
  // Amendment (surface switch): the four branches below are all
  // role-derived, which is why the customer surface used to be
  // unreachable for anyone holding a role — an owner who is also a
  // master matched branch 1 or 2 and never fell through to
  // `CustomerRoutes`. The two explicit-intent checks are therefore
  // placed ABOVE the whole cascade rather than inside any branch:
  //
  //   - an explicit choice must beat a role-derived default, and
  //   - putting them first leaves branches 1-5 byte-for-byte as they
  //     were, so the solo / dual-role / single-role behaviour of a
  //     user who never touched the chooser is unchanged.
  //
  // Both are gated on `multiRole`: a plain customer has nothing to
  // switch between, and a stale key from a revoked role must never
  // divert a single-role user (the cleanup effect above also wipes
  // it, but the gate makes that a safety net rather than a
  // load-bearing invariant).
  const multiRole = hasAdmin && hasMaster;
  if (multiRole && chooserRequested) {
    return <UnifiedLanding me={me} />;
  }
  if (
    multiRole &&
    surfacePref === "customer" &&
    !isStaffSurfacePath(location.pathname)
  ) {
    // Ровно та же поверхность, что у обычного клиента (DRF-1469).
    // Выход обратно к «Сменить режим» есть на ней самой, поэтому
    // отдельного поведения для многоролевого больше нет.
    //
    // DRF-2818 — кроме рабочего адреса. Владелец-мастер в режиме «Клиент»
    // нажимал в салонном боте «Расписание» и получал «Доступ мастера ещё
    // не подтверждён»: клиентское дерево отдавалось на любом адресе, а
    // `/master/*` и `/admin/*` в нём — экран для того, кому роль не
    // выдана. На рабочем адресе каскад идёт дальше, по ролям. Сохранённый
    // «Клиент» при этом остаётся: вернувшись на «/» или открыв приложение
    // без кнопки, человек снова на клиентской поверхности.
    return <CustomerRoutes />;
  }
  // DRF-2687 — третье явное намерение: АДРЕС клиентской поверхности.
  //
  // Сотрудник салона пользуется ботом и как клиент. Кнопка из клиентского
  // чата («Открыть и разрешить» дневник питания, «Мои записи», «Моя цель»,
  // перенос записи…) несёт payload с целью `/customer/*`, и
  // `useStartParamRedirect` приводит на неё до первого монтирования
  // дерева. Но ветки ниже выбирают дерево по роли, а ни в одном рабочем
  // дереве `/customer/*` нет: catch-all возвращал мастера на
  // `/master/dashboard`, админа — на его посадку, соло — на
  // `/solo/my-day`. Согласие на дневник дать было негде (живой проход
  // 30.09). Теперь тому, у кого есть рабочая роль, на клиентском адресе
  // отдаётся ровно клиентская поверхность.
  //
  // Не трогает `last surface`: кнопка — разовое намерение, следующий
  // запуск без payload открывает кабинет, как раньше. Обычный клиент сюда
  // не заходит — у него `CustomerRoutes` и так последняя ветка.
  //
  // DRF-2918 — обратно в кабинет отсюда ведёт полоса «Вернуться в кабинет»
  // (решение и подпись — ответ 08.10). Она стоит над каждым клиентским
  // экраном этой ветки, а не в профиле: с экрана согласия сканера до
  // профиля три нажатия, с карточки рекомендации пути нет вовсе. Условия
  // на число ролей нет нарочно — соло-мастер и владелец-мастер приходят
  // сюда так же, а их «Сменить режим» живёт только в профиле. В ветке
  // режима «Клиент» выше полосы нет: там «/» остаётся клиентским, и выход
  // оттуда — «Сменить режим».
  if ((hasAdmin || hasMaster) && isCustomerSurfacePath(location.pathname)) {
    return (
      <>
        <CabinetReturnBar />
        <CustomerRoutes />
      </>
    );
  }
  if (isSolo && hasMaster) {
    return <UnifiedSoloSurface me={me} />;
  }
  if (hasAdmin && hasMaster) {
    return <UnifiedAdminMasterRoutes me={me} />;
  }
  if (hasAdmin) return <AdminRoutes me={me} />;
  if (hasMaster) return <MasterRoutes />;
  return <CustomerRoutes />;
}
