/**
 * Electron main process: window lifecycle and engine control wiring.
 *
 * Security posture (implementation.md §11): context isolation enabled,
 * Node integration disabled, sandbox on, and only the narrow preload API
 * exposed to the renderer. The engine is stopped when the app quits —
 * closing the shell must not leave an unmanaged engine (architecture.md §5;
 * background-running policy is a later, deliberate decision).
 */

import fs from "node:fs";
import { app, BrowserWindow, ipcMain, shell } from "electron";
import path from "node:path";
import { EngineSupervisor } from "./process-manager";
import { isAllowedExternalUrl } from "./urls";

let mainWindow: BrowserWindow | null = null;
let supervisor: EngineSupervisor | null = null;

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) {
        mainWindow.restore();
      }
      mainWindow.focus();
    }
  });

  const createWindow = (): void => {
    mainWindow = new BrowserWindow({
      width: 1024,
      height: 720,
      title: "trend-setter",
      webPreferences: {
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        preload: path.join(__dirname, "preload.js"),
      },
    });
    void mainWindow.loadFile(path.join(__dirname, "../dist/index.html"));
    mainWindow.on("closed", () => {
      mainWindow = null;
    });
  };

  app.whenReady().then(() => {
    // Use the bundled engine exe when it exists (packaged mode);
    // fall back to the venv Python for development.
    // Check multiple possible locations because resourcesPath and
    // getAppPath can resolve differently across packaging modes.
    const candidates = [
      path.join(process.resourcesPath, "engine", "trendbot-engine.exe"),
      path.join(path.dirname(app.getAppPath()), "engine", "trendbot-engine.exe"),
      path.join(path.dirname(process.execPath), "resources", "engine", "trendbot-engine.exe"),
    ];
    const packagedEnginePath = candidates.find((p) => fs.existsSync(p));
    // Diagnostic: write the detection result for debugging packaged builds.
    try {
      const diagDir = path.dirname(process.execPath);
      fs.writeFileSync(
        path.join(diagDir, "engine-detection.json"),
        JSON.stringify({ candidates, found: packagedEnginePath ?? "NOT FOUND" }, null, 2),
      );
    } catch {
      // diagnostic write is best effort
    }
    supervisor = new EngineSupervisor({
      repoRoot: path.resolve(app.getAppPath(), "..", ".."),
      packagedEnginePath,
    });

    ipcMain.handle("engine:get-status", () => supervisor?.getStatus() ?? null);
    ipcMain.handle("engine:start", () => supervisor?.start());
    ipcMain.handle("engine:stop", () => supervisor?.stop());

    // Coinbase wizard: the renderer never holds the session token — the
    // main process performs the engine requests on its behalf.
    ipcMain.handle("coinbase:get-status", () => supervisor?.engineRequest("/coinbase/connection"));
    ipcMain.handle("coinbase:connect", (_event, payload: { keyName: string; privateKeyPem: string }) =>
      supervisor?.engineRequest("/coinbase/credentials", "POST", {
        key_name: payload.keyName,
        private_key_pem: payload.privateKeyPem,
      }),
    );
    ipcMain.handle("coinbase:test", () => supervisor?.engineRequest("/coinbase/test-connection", "POST"));
    ipcMain.handle("coinbase:disconnect", () => supervisor?.engineRequest("/coinbase/disconnect", "POST"));
    ipcMain.handle("market-data:get-status", () => supervisor?.engineRequest("/market-data/status"));
    ipcMain.handle(
      "strategy:get-current",
      (_event, payload?: { productId?: string; strategyName?: string }) => {
        const params = new URLSearchParams();
        if (payload?.productId === "BTC-USD" || payload?.productId === "ETH-USD") {
          params.set("product_id", payload.productId);
        }
        if (
          payload?.strategyName === "ema_rsi_baseline" ||
          payload?.strategyName === "donchian_breakout"
        ) {
          params.set("strategy_name", payload.strategyName);
        }
        const query = params.toString();
        return supervisor?.engineRequest(
          `/strategy/current${query ? `?${query}` : ""}`,
        );
      },
    );
    ipcMain.handle("strategy:save-config", (_event, payload: Record<string, unknown>) =>
      supervisor?.engineRequest("/strategy/config", "POST", payload),
    );
    ipcMain.handle("strategy:evaluate", (_event, payload: Record<string, unknown>) =>
      supervisor?.engineRequest("/strategy/evaluate", "POST", payload),
    );
    ipcMain.handle("backtest:run", (_event, payload: Record<string, unknown>) =>
      supervisor?.engineRequest("/backtest/run", "POST", payload),
    );
    ipcMain.handle("backtest:runs", () => supervisor?.engineRequest("/backtest/runs"));
    ipcMain.handle("backtest:compare", (_event, payload: Record<string, unknown>) =>
      supervisor?.engineRequest("/backtest/compare", "POST", payload),
    );
    ipcMain.handle("paper:control", (_event, payload: { path: string; body: Record<string, unknown> }) =>
      supervisor?.engineRequest(payload.path, "POST", payload.body),
    );
    ipcMain.handle("paper:status", () => supervisor?.engineRequest("/paper/status"));
    ipcMain.handle("paper:trades", (_event, payload?: { accountKind?: string }) => {
      const kind = payload?.accountKind === "donchian" ? "donchian" : "paper";
      return supervisor?.engineRequest(`/paper/trades?account_kind=${kind}`);
    });
    ipcMain.handle("candles:get", (_event, payload: { productId?: string; timeframe: string }) => {
      const productId = payload.productId === "ETH-USD" ? "ETH-USD" : "BTC-USD";
      return supervisor?.engineRequest(
        `/candles?product_id=${productId}&timeframe=${payload.timeframe}`,
      );
    });
    ipcMain.handle("notifications:get-email", () =>
      supervisor?.engineRequest("/notifications/email"),
    );
    ipcMain.handle("notifications:save-email", (_event, payload: Record<string, unknown>) =>
      supervisor?.engineRequest("/notifications/email", "POST", payload),
    );
    ipcMain.handle("notifications:test-email", () =>
      supervisor?.engineRequest("/notifications/email/test", "POST"),
    );

    ipcMain.handle("shell:open-external", (_event, url: string) => {
      if (!isAllowedExternalUrl(url)) {
        throw new Error("This link is not on the allowed list.");
      }
      return shell.openExternal(url);
    });

    void supervisor.start();
    createWindow();

    app.on("activate", () => {
      if (BrowserWindow.getAllWindows().length === 0) {
        createWindow();
      }
    });
  });

  app.on("window-all-closed", () => {
    app.quit();
  });

  app.on("before-quit", (event) => {
    if (supervisor && supervisor.getStatus().state !== "stopped") {
      event.preventDefault();
      void supervisor.stop().then(() => app.quit());
    }
  });
}
