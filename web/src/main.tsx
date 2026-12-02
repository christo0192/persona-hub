import "@fontsource/ibm-plex-sans/400.css";
import "@fontsource/ibm-plex-sans/500.css";
import "@fontsource/ibm-plex-sans/600.css";
import "@fontsource/ibm-plex-mono/400.css";
import "@fontsource/ibm-plex-mono/500.css";
import "./styles/tokens.css";
import "./styles/hub.css";
import "./styles/app.css";

import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createApiClient, setApiClient } from "./api/client";
import { createQueryClient } from "./api/queries";
import { App } from "./app/App";
import { createAuth } from "./auth";
import { configProblem, readConfig } from "./config";
import { writeGate } from "./state/writeGate";

async function start() {
  const root = createRoot(document.getElementById("root") as HTMLElement);
  const config = readConfig();
  const problem = configProblem(config);
  if (problem) {
    root.render(
      <div className="solo">
        <p className="solo-brand">Persona Hub</p>
        <div className="card solo-card">
          <div className="card-b solo-b">
            <h1>Persona Hub is not set up</h1>
            <p className="muted">{problem}. See web/.env.example.</p>
          </div>
        </div>
      </div>,
    );
    return;
  }

  const auth = await createAuth(config);
  setApiClient(
    createApiClient({
      url: config.supabaseUrl,
      anonKey: config.supabaseAnonKey,
      tokens: {
        getAccessToken: (opts) => auth.getAccessToken(opts),
        onSessionEnded: () => void auth.signOut(),
      },
      writesPaused: writeGate.isPaused,
    }),
  );

  root.render(
    <StrictMode>
      <App auth={auth} queryClient={createQueryClient()} />
    </StrictMode>,
  );
}

void start();
