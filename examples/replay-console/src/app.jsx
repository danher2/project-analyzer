import { BrowserRouter, Routes, Route } from "react-router-dom";
import ViewReplayTopics from "./pages/replay-topic";
import ViewMessages from "./pages/error-message";
import ViewSuccess from "./pages/replay-success";

export default function App() {
  return (
    <BrowserRouter basename={process.env.BASE_ROUTE}>
      <Routes>
        <Route path="/replay" element={<ViewReplayTopics />} />
        <Route path="/errorPage" element={<ViewMessages />} />
        <Route path="/replaySuccess" element={<ViewSuccess />} />
        <Route path="/" element={<ViewReplayTopics />} />
      </Routes>
    </BrowserRouter>
  );
}
