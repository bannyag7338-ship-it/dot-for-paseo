import type { PluginServerContext } from "@getpaseo/plugin/server";
import type { ProviderRegistration } from "@getpaseo/plugin/server/provider";
import { runAcpProvider } from "@getpaseo/plugin/server/acp";
import { dotSettings } from "./shared/settings";
import { createDotProvider } from "./server/provider";

export default function contribute(server: PluginServerContext) {
  const settings = server.registerSettings(dotSettings);
  server.registerProvider(
    createDotProvider({
      settings,
      icon: "icon.svg",
      runAcp: (options) => runAcpProvider(options),
    }) as ProviderRegistration,
  );
  return () => {};
}
