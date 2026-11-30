import React from "react";
import { beforeAll, afterAll, afterEach, test, expect, vi } from "vitest";
import { render, screen, fireEvent, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { safeUrl, historySchema, storage } from "./api";
import { Home } from "./Home";
import { Language } from "./ui";
import { I } from "./i18n";

const server = setupServer(
  http.get("http://localhost/api/history", () =>
    HttpResponse.json({
      ok: true,
      jobs: [],
      next_before: null,
      next_before_id: null,
    }),
  ),
);
beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterEach(() => {
  cleanup();
  server.resetHandlers();
});
afterAll(() => server.close());
test("history contract validates mock responses", async () => {
  const data = await fetch("http://localhost/api/history").then((r) =>
    r.json(),
  );
  expect(historySchema.parse(data).jobs).toEqual([]);
  expect(() => historySchema.parse({ ok: true, jobs: "broken" })).toThrow();
});
test("external links reject executable URLs", () => {
  expect(safeUrl("javascript:alert(1)")).toBeUndefined();
  expect(safeUrl("https://example.com")).toBe("https://example.com/");
});
test("translations preserve matching keys", () =>
  expect(Object.keys(I.uk).sort()).toEqual(Object.keys(I.en).sort()));
test("form switches quality to bitrate and keeps draft", () => {
  storage.set("draft", "https://example.com");
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Language.Provider value="en">
        <Home jobs={[]} />
      </Language.Provider>
    </QueryClientProvider>,
  );
  expect(screen.getByLabelText("Video or post link")).toHaveProperty(
    "value",
    "https://example.com",
  );
  fireEvent.click(screen.getByRole("button", { name: "MP3" }));
  expect(screen.getByLabelText("Bitrate")).toBeTruthy();
  expect(screen.queryByLabelText("Quality")).toBeNull();
  expect(
    screen.getByRole("button", { name: "Download to Telegram" }),
  ).toHaveProperty("disabled", true);
});
test("settings form renders group notice delete delay in Behavior and saves updates", async () => {
  let savedBody: Record<string, unknown> | undefined;
  server.use(
    http.get("*/api/settings", () =>
      HttpResponse.json({
        ok: true,
        settings: {
          lang: "en",
          whitelist: "0",
          notify_no_access: "0",
          cache: "1",
          engine_pref: "auto",
          titles_mode: "private",
          audio_too: "0",
          flags: {
            thumbnails: "1",
            verify_media: "1",
            verify_deep: "0",
            eng_cobalt: "1",
            eng_tikwm: "1",
            ytdlp_sleep: "0",
          },
          tunables: {
            cache_max: 200,
            cache_clear_days: 0,
            max_height: 720,
            long_max_height: 2160,
            long_min_height: 1080,
            playlist_max: 20,
            long_job_notify: 60,
            group_notice_delete_sec: 30,
            cookies_warn_days: 3,
            max_links: 10,
            max_per_user: 3,
            chat_interval: 1,
            flood_retries: 5,
            job_retries: 1,
            job_retry_delay: 5,
            cobalt_retries: 2,
            cobalt_retry_delay: 1,
            max_concurrent: 8,
            frag_concurrency: 5,
            check_minutes: 15,
          },
          cache_info: { entries: 0, max: 200 },
          cookies_info: { present: false, days: null, updated: null },
        },
      }),
    ),
    http.post("*/api/settings", async ({ request }) => {
      savedBody = (await request.json()) as Record<string, unknown>;
      return HttpResponse.json({ ok: true });
    }),
  );
  window.Telegram = { WebApp: { initData: "test-init-data" } };
  try {
    vi.resetModules();
    const [{ QueryClient: QC, QueryClientProvider: QCP }, { AdminSettings }, { Language: Lang }] =
      await Promise.all([
        import("@tanstack/react-query"),
        import("./Settings"),
        import("./ui"),
      ]);
    const qc = new QC({ defaultOptions: { queries: { retry: false } } });
    render(
      <QCP client={qc}>
        <Lang.Provider value="en">
          <AdminSettings />
        </Lang.Provider>
      </QCP>,
    );
    const input = await screen.findByLabelText("Auto-delete group notices after, s");
    const behaviorGroup = input.closest("details");
    expect(behaviorGroup?.querySelector("summary")?.textContent).toBe("Quality & behaviour");
    expect(input.getAttribute("min")).toBe("0");
    expect(input.getAttribute("max")).toBe("3600");
    expect(input.getAttribute("step")).toBe("1");
    expect((input as HTMLInputElement).value).toBe("30");

    fireEvent.change(input, { target: { value: "15" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await screen.findByText("Saved");
    expect(savedBody?.group_notice_delete_sec).toBe("15");
  } finally {
    delete window.Telegram;
  }
});
