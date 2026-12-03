import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../api/client";
import { VacancyDetailPage } from "./VacancyDetailPage";

const vacancy = {
  presentation_key: "business:abc123",
  vacancy_id: 1,
  source: "hh",
  external_id: "102",
  member_count: 2,
  company: "Example Company",
  title: "Python Developer",
  salary_text: "200 000 ₽",
  location: "Самара",
  work_format: "Удалённо",
  working_hours: "8 часов",
  experience_min_years: 1,
  experience_max_years: 3,
  published_at: "2026-09-01T10:00:00Z",
  first_seen_at: "2026-09-02T10:00:00Z",
  last_seen_at: "2026-09-03T10:00:00Z",
  url: "https://samara.hh.ru/vacancy/102",
  description: "Первый абзац вакансии.\n\nВторой абзац вакансии.",
  skills: ["Python", "FastAPI"],
  analysis: { priority: "P1" as const, final_score: 95, relevance: 9, track: "python", summary: "Релевантная backend роль", reason: "Есть Python и API интеграции.", risks: ["experience_stretch"], hard_blockers: [] },
  profile_ids: ["ai_automation_keywords"],
  query_variant_ids: ["ai-ru"],
  provenance_tracks: ["main"],
  run_ids: ["run-1"],
  applications: [],
  user_state: { id: null, presentation_key: "business:abc123", user_priority: null, comment: null, vacancy_status: "active" as const, created_at: null, updated_at: null },
  members: [
    { source: "hh", external_id: "102", url: "https://samara.hh.ru/vacancy/102", title: "Python Developer", company: "Example Company", location: "Самара", representative: true },
    { source: "hh", external_id: "101", url: "https://kazan.hh.ru/vacancy/101", title: "Python Developer", company: "Example Company", location: "Казань", representative: false }
  ]
};

const useVacancyDetail = vi.fn();
const useSearchProfiles = vi.fn();
const useCreateApplication = vi.fn();
const useUpdateApplication = vi.fn();
const useUpdateVacancyUserState = vi.fn();
const useDeleteVacancy = vi.fn();
const useDeleteApplication = vi.fn();
vi.mock("../hooks/useOrchestrator", () => ({
  useVacancyDetail: (...args: unknown[]) => useVacancyDetail(...args),
  useSearchProfiles: () => useSearchProfiles(),
  useCreateApplication: () => useCreateApplication(),
  useUpdateApplication: () => useUpdateApplication(),
  useUpdateVacancyUserState: () => useUpdateVacancyUserState(),
  useDeleteVacancy: () => useDeleteVacancy(),
  useDeleteApplication: () => useDeleteApplication()
}));

function renderPage(entry: string | { pathname: string; state?: unknown } = "/vacancies/business%3Aabc123") {
  return render(<MemoryRouter initialEntries={[entry]}><Routes><Route path="/vacancies/:presentationKey" element={<VacancyDetailPage />} /><Route path="/vacancies" element={<p>Vacancies list</p>} /></Routes></MemoryRouter>);
}

describe("VacancyDetailPage", () => {
  beforeEach(() => {
    useVacancyDetail.mockReturnValue({ data: vacancy, isLoading: false, isError: false });
    useSearchProfiles.mockReturnValue({ data: { profiles: [{ id: "ai_automation_keywords", name: "AI Automation" }] }, isError: false });
    useCreateApplication.mockReturnValue({ isPending: false, error: null, mutateAsync: vi.fn() });
    useUpdateApplication.mockReturnValue({ isPending: false, error: null, mutateAsync: vi.fn() });
    useUpdateVacancyUserState.mockReturnValue({ isPending: false, isError: false, mutateAsync: vi.fn().mockResolvedValue({}) });
    useDeleteVacancy.mockReturnValue({ isPending: false, isError: false, mutate: vi.fn() });
    useDeleteApplication.mockReturnValue({ isPending: false, error: null, mutate: vi.fn() });
  });
  afterEach(() => cleanup());

  it("renders a direct detail route with analysis, description and members", () => {
    renderPage();

    expect(useVacancyDetail).toHaveBeenLastCalledWith("business:abc123", "career");
    expect(screen.getByRole("heading", { name: "Python Developer" })).toBeInTheDocument();
    expect(screen.getByText("200 000 ₽")).toBeInTheDocument();
    expect(screen.getByText("Первый абзац вакансии.")).toBeInTheDocument();
    expect(screen.getByText("Есть Python и API интеграции.")).toBeInTheDocument();
    expect(screen.getByText("AI Automation")).toBeInTheDocument();
    expect(screen.getByText("Региональные копии: 2")).toBeInTheDocument();
    expect(screen.getByText("Представитель")).toBeInTheDocument();
    expect(screen.getByText("Отклик не отправлен")).toBeInTheDocument();
    expect(screen.getByText("Не оценено")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Открыть оригинал" })).toHaveAttribute("href", vacancy.url);
  });

  it("confirms deletion from detail and returns to the vacancy list", () => {
    const mutate = vi.fn((_key, options) => options.onSuccess());
    useDeleteVacancy.mockReturnValue({ isPending: false, isError: false, mutate });
    vi.stubGlobal("confirm", vi.fn(() => true));
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Удалить" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Удалить" }));
    expect(mutate).toHaveBeenCalledWith("business:abc123", expect.any(Object));
    expect(screen.getByText("Vacancies list")).toBeInTheDocument();
  });

  it("edits user state independently from AI priority", async () => {
    const updateUserState = vi.fn().mockResolvedValue({});
    useUpdateVacancyUserState.mockReturnValue({ isPending: false, isError: false, mutateAsync: updateUserState });
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "Изменить" }));
    fireEvent.change(screen.getByRole("combobox", { name: "Мой приоритет" }), { target: { value: "P3" } });
    fireEvent.change(screen.getByRole("combobox", { name: "Статус вакансии" }), { target: { value: "archived" } });
    fireEvent.change(screen.getByRole("textbox", { name: "Комментарий" }), { target: { value: "Слишком высокий уровень требований" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(updateUserState).toHaveBeenCalledWith({ presentationKey: "business:abc123", searchTrack: "career", payload: { user_priority: "P3", vacancy_status: "archived", comment: "Слишком высокий уровень требований" } }));
  });

  it("edits the side-work override in the selected track", async () => {
    const updateUserState = vi.fn().mockResolvedValue({});
    useUpdateVacancyUserState.mockReturnValue({ isPending: false, isError: false, mutateAsync: updateUserState });
    renderPage("/vacancies/business%3Aabc123?search_track=side_work");
    expect(useVacancyDetail).toHaveBeenLastCalledWith("business:abc123", "side_work");
    fireEvent.click(screen.getByRole("button", { name: "Изменить" }));
    fireEvent.change(screen.getByRole("combobox", { name: "Мой приоритет" }), { target: { value: "SP1" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(updateUserState).toHaveBeenCalledWith(expect.objectContaining({ searchTrack: "side_work", payload: expect.objectContaining({ user_priority: "SP1" }) })));
  });

  it("creates a side-work application with its track context", async () => {
    const createApplication = vi.fn().mockResolvedValue({});
    useCreateApplication.mockReturnValue({ isPending: false, error: null, mutateAsync: createApplication });
    renderPage("/vacancies/business%3Aabc123?search_track=side_work");
    fireEvent.click(screen.getByRole("button", { name: "Добавить отклик" }));
    fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(createApplication).toHaveBeenCalledWith(expect.objectContaining({ payload: expect.objectContaining({ search_track: "side_work" }) })));
  });

  it("shows all group applications and creates a canonical application", async () => {
    const createApplication = vi.fn().mockResolvedValue({ id: 3 });
    useCreateApplication.mockReturnValue({ isPending: false, error: null, mutateAsync: createApplication });
    useVacancyDetail.mockReturnValue({ data: {
      ...vacancy,
      applications: [{
        application: { id: 2, vacancy_id: 2, status: "rejected", applied_at: "2026-09-04T10:00:00Z", application_text: "Текст", employer_response: "Спасибо, нет", response_received_at: "2026-09-05T10:00:00Z", interview_at: null, offer_at: null, notes: null, platform: "hh", created_at: "2026-09-04T10:00:00Z", updated_at: "2026-09-05T10:00:00Z" },
        source: "hh", external_id: "101", url: "https://kazan.hh.ru/vacancy/101", representative_member: false, current: true
      }]
    }, isLoading: false, isError: false });
    renderPage();

    expect(screen.getByText("Текущий отклик")).toBeInTheDocument();
    expect(screen.getByText("Спасибо, нет")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Добавить ещё" }));
    fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(createApplication).toHaveBeenCalledWith(expect.objectContaining({ vacancyId: 1, payload: expect.objectContaining({ status: "submitted", platform: "hh" }) })));
  });

  it("reports an application delete failure separately from save errors", () => {
    useDeleteApplication.mockReturnValue({ isPending: false, error: new Error("failed"), mutate: vi.fn() });
    useVacancyDetail.mockReturnValue({ data: { ...vacancy, applications: [{
      application: { id: 2, vacancy_id: 2, status: "rejected", applied_at: null, application_text: null, employer_response: null, response_received_at: null, interview_at: null, offer_at: null, notes: null, platform: "hh", created_at: "2026-09-04T10:00:00Z", updated_at: "2026-09-05T10:00:00Z" },
      source: "hh", external_id: "101", url: null, representative_member: false, current: true
    }] }, isLoading: false, isError: false });
    renderPage();
    fireEvent.click(screen.getAllByRole("button", { name: "Изменить" })[0]);
    expect(screen.getByText("Не удалось удалить отклик.")).toBeInTheDocument();
    expect(screen.queryByText(/Не удалось сохранить отклик/)).not.toBeInTheDocument();
  });

  it("falls back to raw profile ids when metadata is unavailable", () => {
    useSearchProfiles.mockReturnValue({ data: undefined, isError: true });
    renderPage();

    expect(screen.getByText("ai_automation_keywords")).toBeInTheDocument();
  });

  it("does not render CRM synchronization controls", () => {
    renderPage();

    expect(screen.queryByText(/CRM/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Повторить синхронизацию/ })).not.toBeInTheDocument();
  });

  it("does not execute description HTML", () => {
    useVacancyDetail.mockReturnValue({ data: { ...vacancy, description: "<img src=x onerror=alert(1)>Безопасный текст" }, isLoading: false, isError: false });
    renderPage();

    expect(screen.getByText("<img src=x onerror=alert(1)>Безопасный текст")).toBeInTheDocument();
    expect(screen.queryByRole("img")).not.toBeInTheDocument();
  });

  it("renders a discovered vacancy without description or analysis", () => {
    useVacancyDetail.mockReturnValue({ data: { ...vacancy, description: null, analysis: null, salary_text: null, url: null, preliminary_outcome: { outcome: "rejected_by_policy", outcome_source: "policy", processing_state: "preliminary_rejected", score: null, confidence: null, summary: null, provider: null, model: null, prompt_version: null, error_code: null, run_id: "run-1", updated_at: "2026-11-09T10:00:00Z" } }, isLoading: false, isError: false });
    renderPage();

    expect(screen.getByText("Полное описание ещё не загружено.")).toBeInTheDocument();
    expect(screen.getByText("Оценка ещё не сформирована.")).toBeInTheDocument();
    expect(screen.getByText("Отклонено правилом")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Открыть оригинал" })).not.toBeInTheDocument();
  });

  it("renders loading, not found and generic error states", () => {
    useVacancyDetail.mockReturnValue({ data: undefined, isLoading: true, isError: false });
    const { unmount } = renderPage();
    expect(screen.getByText("Загрузка вакансии…")).toBeInTheDocument();
    unmount();

    useVacancyDetail.mockReturnValue({ data: undefined, isLoading: false, isError: true, error: new ApiError("Not found", 404) });
    renderPage();
    expect(screen.getByText("Вакансия не найдена")).toBeInTheDocument();
    cleanup();

    useVacancyDetail.mockReturnValue({ data: undefined, isLoading: false, isError: true, error: new Error("network") });
    renderPage();
    expect(screen.getByText("Не удалось загрузить вакансию.")).toBeInTheDocument();
  });

  it("preserves a list back target when navigation state is present", () => {
    renderPage({ pathname: "/vacancies/business%3Aabc123", state: { from: { pathname: "/vacancies", search: "?priority=P1&offset=25" } } });

    expect(screen.getByRole("link", { name: "Назад к вакансиям" })).toHaveAttribute("href", "/vacancies?priority=P1&offset=25");
  });
});
