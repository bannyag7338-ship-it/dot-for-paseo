import { defineSettings } from "@getpaseo/plugin";
import { z } from "zod";

export const dotSettings = defineSettings({
  id: "dot",
  scope: "host",
  version: 1,
  schema: z.object({
    python: z.string().default(""),
    config: z.string().default(""),
    lang: z.enum(["ko", "en"]).default("en"),
    confirm: z.boolean().default(false),
  }),
});
