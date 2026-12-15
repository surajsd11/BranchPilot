import { Route, BrowserRouter, Routes } from "react-router-dom";
import { LoginScreen } from "./components/LoginScreen";
import { AppShell } from "./pages/AppShell";
import { DocsPage } from "./pages/DocsPage";
import { ReplayPage } from "./pages/ReplayPage";

export default function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/" element={<LoginScreen />} />
        <Route path="/app" element={<AppShell />} />
        {/* Public, unauthenticated -- no api.me() gate, see DocsPage.tsx */}
        <Route path="/docs" element={<DocsPage />} />
        {/* Also public -- the whole point is that it works without an
            account (claude/replay-demo-plan.md). */}
        <Route path="/replay" element={<ReplayPage />} />
      </Routes>
    </BrowserRouter>
  );
}
