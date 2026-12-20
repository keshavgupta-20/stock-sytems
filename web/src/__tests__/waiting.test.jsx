import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import { AppProvider, _cache } from "../context";
import { HoldsPage } from "../pages/Approvals";
import Waiting from "../pages/Waiting";
import { META, mockApi } from "./helpers";

afterEach(() => { cleanup(); _cache.clear(); });

const HOLD = { id: 7, symbol: "ABB", fy: "FY26", step: "download", attempt: 1, reason: "not_on_nse",
  detail: "NSE lists no report", action_needed: "Upload", status: "waiting_owner", created_at: "2026-12-01 10:00:00", company_id: 3 };

function renderAt(url, element) {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <AppProvider><Routes><Route path={url.split("?")[0]} element={element} /></Routes></AppProvider>
    </MemoryRouter>,
  );
}

// a tiny fake server: holds and waiting lists that the POSTs change
function fakeServer() {
  const state = { holds: [{ ...HOLD }], waiting: [] };
  mockApi({
    "/api/meta": () => ({ ...META, open_holds: state.holds.length, waiting: state.waiting.length }),
    "/api/holds/move-to-waiting": () => { throw new Error("bulk not used"); },
    "/api/holds/7/move-to-waiting": (_, o) => {
      const body = JSON.parse(o.body);
      state.holds = [];
      state.waiting = [{ id: 11, symbol: "ABB", fy: "FY26", name: "ABB India", reason: body.reason, expected_by: null,
        days_waiting: 0, overdue: false, hold_reason: "not_on_nse", company_id: 3 }];
      return { ok: true, ids: [11], message: "ABB FY26 moved to Waiting" };
    },
    "/api/waiting/move-to-hold": () => { state.waiting = []; state.holds = [{ ...HOLD, id: 8 }]; return { ok: true, hold_ids: [8], message: "ABB FY26 moved back" }; },
    "/api/holds": () => state.holds,
    "/api/waiting": () => state.waiting,
  });
  return state;
}

describe("Move to Waiting (Holds & uploads)", () => {
  it("the Move to Waiting form needs a reason", async () => {
    fakeServer();
    renderAt("/holds", <HoldsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Move to Waiting" }));
    const move = screen.getByRole("button", { name: "Move" });
    expect(move.disabled).toBe(true);
    fireEvent.change(screen.getByPlaceholderText(/Why it waits/), { target: { value: "Year ends in December" } });
    expect(move.disabled).toBe(false);
  });

  it("after a move the card disappears and Undo brings it back", async () => {
    const state = fakeServer();
    renderAt("/holds", <HoldsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Move to Waiting" }));
    fireEvent.click(screen.getByText("Year ends in December, report not out yet"));
    fireEvent.click(screen.getByRole("button", { name: "Move" }));
    await screen.findByText("✔ Nothing on hold");
    expect(state.waiting[0].reason).toBe("Year ends in December, report not out yet");
    fireEvent.click(await screen.findByRole("button", { name: "Undo" }));
    await screen.findByText("NSE lists no report");
    expect(state.waiting).toEqual([]);
  });
});

describe("Waiting page", () => {
  it("lists rows, and Move to Holds removes the row", async () => {
    const state = fakeServer();
    state.holds = [];
    state.waiting = [{ id: 11, symbol: "ABB", fy: "FY26", name: "ABB India", reason: "Company files late",
      expected_by: "2020-01-01", days_waiting: 12, overdue: true, hold_reason: "not_on_nse", company_id: 3 }];
    renderAt("/waiting", <Waiting />);
    const row = (await screen.findByText("Company files late")).closest("tr");
    expect(within(row).getByText(/overdue/)).toBeTruthy();
    fireEvent.click(within(row).getByText("Move to Holds"));
    fireEvent.click(within(row).getByRole("button", { name: "Move" }));
    await screen.findByText("Nothing waiting.");
    await waitFor(() => expect(state.holds.length).toBe(1));
  });
});
