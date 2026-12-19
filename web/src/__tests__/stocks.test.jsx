import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import ErrorBoundary from "../components/ErrorBoundary";
import { AppProvider, _cache } from "../context";
import Stocks from "../pages/Stocks";
import { META, mockApi, stockRows } from "./helpers";

afterEach(() => { cleanup(); _cache.clear(); sessionStorage.clear(); });

function FakeCompany() {
  const navigate = useNavigate();
  const location = useLocation();
  return (
    <div>
      <span>company page</span>
      <span data-testid="back">{location.state?.back}</span>
      <button onClick={() => navigate(-1)}>browser back</button>
    </div>
  );
}

function renderAt(url) {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <AppProvider>
        <Routes>
          <Route path="/stocks" element={<Stocks />} />
          <Route path="/company/:id" element={<FakeCompany />} />
        </Routes>
      </AppProvider>
    </MemoryRouter>,
  );
}

describe("All stocks page (B4, B11)", () => {
  it("stocks keeps page 2 after opening a stock and going back", async () => {
    mockApi({ "/api/meta": META, "/api/stocks": { older: "FY25", newer: "FY26", rows: stockRows(250) } });
    renderAt("/stocks");
    await screen.findByText("Page 1 of 3");
    fireEvent.click(screen.getByText("Next ›"));
    await screen.findByText("Page 2 of 3");
    fireEvent.click(screen.getByText("S101"));
    await screen.findByText("company page");
    expect(screen.getByTestId("back").textContent).toBe("/stocks?page=2");
    fireEvent.click(screen.getByText("browser back"));
    await screen.findByText("Page 2 of 3");
    expect(screen.getByText("S101")).toBeTruthy();
  });

  it("sort survives the round trip too", async () => {
    mockApi({ "/api/meta": META, "/api/stocks": { older: "FY25", newer: "FY26", rows: stockRows(250) } });
    renderAt("/stocks?sort=symbol&dir=desc&page=3");
    await screen.findByText("Page 3 of 3");
    expect(screen.getAllByRole("row")[1].textContent).toContain("S050");
  });

  it("/stocks?status=foo shows all stocks", async () => {
    mockApi({ "/api/meta": META, "/api/stocks": { older: "FY25", newer: "FY26", rows: stockRows(5) } });
    renderAt("/stocks?status=foo");
    await screen.findByText("S001");
    expect(screen.getByText(/5 of 5/)).toBeTruthy();
  });

  it("a page past the end shows the last page", async () => {
    mockApi({ "/api/meta": META, "/api/stocks": { older: "FY25", newer: "FY26", rows: stockRows(150) } });
    renderAt("/stocks?page=9");
    await screen.findByText("Page 2 of 2");
  });
});

describe("ErrorBoundary (B11)", () => {
  it("ErrorBoundary shows message on render error", () => {
    const Boom = () => { throw new Error("kaput"); };
    const err = console.error;
    console.error = () => {};
    try {
      render(<ErrorBoundary resetKey="/a"><Boom /></ErrorBoundary>);
    } finally {
      console.error = err;
    }
    expect(screen.getByText("This page hit an error")).toBeTruthy();
    expect(screen.getByText("kaput")).toBeTruthy();
    expect(screen.getByText("Reload page")).toBeTruthy();
  });
});
