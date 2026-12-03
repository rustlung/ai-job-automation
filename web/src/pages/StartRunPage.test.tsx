import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { StartRunPage } from "./StartRunPage";

vi.mock("../hooks/useOrchestrator", () => ({
  useSearchProfiles: () => ({
    data: {
      profiles: [
        { id: "vibecoding_keywords", name: "Vibecoding", track: "main", source_type: "expanded_search", enabled: true, user_selectable: true },
        { id: "side_data_tasks", name: "Side data", track: "main", search_track: "side_work", source_type: "expanded_search", enabled: true, user_selectable: true },
        { id: "test_resume_recommendations", name: "[TEST] Resume recommendations", track: "main", source_type: "resume_recommendations", enabled: true, user_selectable: true, is_test: true },
        { id: "test_expanded_search", name: "[TEST] Expanded search", track: "main", source_type: "expanded_search", enabled: true, user_selectable: true, is_test: true },
        { id: "ai_expanded_search", name: "Legacy", track: "main", source_type: "expanded_search", enabled: true, user_selectable: false }
      ]
    },
    isLoading: false,
    isError: false
  }),
  useStartRun: () => ({ isPending: false, isError: false, mutate: vi.fn() })
}));

afterEach(() => cleanup());

describe("StartRunPage", () => {
  it("disables submission until at least one profile is selected", () => {
    render(<MemoryRouter><StartRunPage /></MemoryRouter>);

    expect(screen.getByRole("button", { name: "Запустить поиск" })).toBeDisabled();
    expect(screen.getByRole("status")).toHaveTextContent("Выберите хотя бы один поисковый профиль.");
    expect(screen.queryByLabelText("Legacy")).not.toBeInTheDocument();
  });

  it("visually marks selectable smoke profiles", () => {
    render(<MemoryRouter><StartRunPage /></MemoryRouter>);
    expect(screen.getAllByText("TEST")).toHaveLength(2);
    expect(screen.getByText("[TEST] Resume recommendations")).toBeInTheDocument();
    expect(screen.getByText("[TEST] Expanded search")).toBeInTheDocument();
  });

  it("isolates tracks and clears the selection when switching", () => {
    render(<MemoryRouter><StartRunPage /></MemoryRouter>);
    fireEvent.click(screen.getByLabelText(/Vibecoding/));
    expect(screen.getByRole("button", { name: "Запустить поиск" })).toBeEnabled();
    fireEvent.change(screen.getByLabelText("Направление поиска"), { target: { value: "side_work" } });
    expect(screen.queryByText("Vibecoding")).not.toBeInTheDocument();
    expect(screen.getByText("Side data")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Запустить поиск" })).toBeDisabled();
    fireEvent.click(screen.getByLabelText(/Side data/));
    fireEvent.change(screen.getByLabelText("Направление поиска"), { target: { value: "career" } });
    expect(screen.getByRole("button", { name: "Запустить поиск" })).toBeDisabled();
  });
});
