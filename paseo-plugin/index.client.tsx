import type { PluginClientContext } from "@getpaseo/plugin/client";
import { DotSettings } from "./client/settings";

export default function contribute(client: PluginClientContext) {
  client.addSettingsScreen({ id: "dot", title: "Dot", icon: "MessageCircle", Component: DotSettings });
  return () => {};
}
