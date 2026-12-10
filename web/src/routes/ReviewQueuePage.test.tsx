import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api/client";
import type { ReviewFlagListResponse, ReviewFlagWithDocument } from "../api/types";
import { ReviewQueuePage } from "./ReviewQueuePage";

function flag(n: number): ReviewFlagWithDocument {
  return {
    id: `flag-${n}`,
    flag_type: "illegible",
    severity: "high",
    explanation: `Faded ink ${n}`,
    status: "open",
    page_id: null,
    region_id: null,
    entity_id: null,
    created_at: "2026-11-02T10:00:00Z",
    status_changed_at: null,
    document_id: `doc-${n}`,
    document_filename: `scan-${n}.png`,
  };
}

function list(flags: ReviewFlagWithDocument[]): ReviewFlagListResponse {
  return { results: flags, limit: 50, offset: 0, total: flags.length };
}

function renderQueue() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <MantineProvider>
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <ReviewQueuePage />
        </MemoryRouter>
      </QueryClientProvider>
    </MantineProvider>,
  );
}

function activeItemText(): string | null {
  const active = document.querySelector('.review-queue-item[data-active="true"]');
  return active ? active.textContent : null;
}

describe("ReviewQueuePage", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("starts with the first flag selected", async () => {
    vi.spyOn(api, "listReviewFlags").mockResolvedValue(list([flag(1), flag(2), flag(3)]));
    renderQueue();

    await screen.findByText("scan-1.png");
    expect(activeItemText()).toContain("scan-1.png");
  });

  it("keeps the selection on the last flag when the selected last flag is resolved", async () => {
    vi.spyOn(api, "listReviewFlags")
      .mockResolvedValueOnce(list([flag(1), flag(2), flag(3)]))
      .mockResolvedValue(list([flag(1), flag(2)]));
    vi.spyOn(api, "updateReviewFlag").mockResolvedValue({ ...flag(3), status: "resolved" });
    renderQueue();

    fireEvent.click(await screen.findByText("Faded ink 3"));
    expect(activeItemText()).toContain("scan-3.png");

    const items = document.querySelectorAll(".review-queue-item");
    fireEvent.click(items[2].querySelector("button") as HTMLButtonElement);

    await waitFor(() => expect(screen.queryByText("scan-3.png")).toBeNull());
    expect(activeItemText()).toContain("scan-2.png");
  });

  it("selects the first flag of a new page after paging", async () => {
    vi.spyOn(api, "listReviewFlags")
      .mockResolvedValueOnce({ ...list([flag(1), flag(2), flag(3)]), total: 53 })
      .mockResolvedValue({ ...list([flag(51), flag(52), flag(53)]), offset: 50, total: 53 });
    renderQueue();

    fireEvent.click(await screen.findByText("Faded ink 3"));
    fireEvent.click(screen.getByRole("button", { name: "Next" }));

    await screen.findByText("scan-51.png");
    expect(activeItemText()).toContain("scan-51.png");
  });
});
