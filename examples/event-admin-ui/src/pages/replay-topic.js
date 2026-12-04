import React from "react";
import { pollingServiceCaller, postToService } from "../services/polling-service-caller";
import TopicTable from "../components/TopicTable";

export default function ViewReplayTopics() {
  const load = () => pollingServiceCaller("/events/api/v1/topics", { status: "FAILED" });
  const replay = (id) => postToService(`/events/api/v1/topics/${id}/replay`, {});
  return <TopicTable onLoad={load} onReplay={replay} />;
}
