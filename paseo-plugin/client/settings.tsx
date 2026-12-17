import { useSettings } from "@getpaseo/plugin/client";
import {
  SettingsAction,
  SettingsCard,
  SettingsInput,
  SettingsSection,
  SettingsSelect,
  SettingsSwitch,
} from "@getpaseo/plugin/client/ui";
import { useState } from "react";
import { dotSettings } from "../shared/settings";

type Draft = { python?: string; config?: string; lang?: "ko" | "en"; confirm?: boolean };

export function DotSettings() {
  const settings = useSettings(dotSettings);
  const [draft, setDraft] = useState<Draft>({});
  if (settings.status === "loading") return null;

  // Stored data that fails the schema (or a failed read) must stay fixable: offer a reset.
  if (settings.status === "invalid" || settings.status === "error") {
    return (
      <SettingsSection title="Dot for Paseo">
        <SettingsCard>
          <SettingsAction
            label="Saved settings cannot be read"
            hint={settings.error}
            actionLabel="Reset to defaults"
            onPress={() => void settings.reset()}
          />
          <SettingsAction label="Try again" actionLabel="Reload" onPress={() => void settings.reload()} />
        </SettingsCard>
      </SettingsSection>
    );
  }

  const values = { ...settings.values, ...draft };
  return (
    <SettingsSection title="Dot for Paseo">
      <SettingsCard>
        <SettingsInput
          label="python"
          hint="Full path to python.exe in the Dot venv, without quotes"
          initialValue={settings.values.python}
          onChangeText={(python) => setDraft((d) => ({ ...d, python }))}
        />
        <SettingsInput
          label="config"
          hint="Full path to the chat.toml made by init, without quotes"
          initialValue={settings.values.config}
          onChangeText={(config) => setDraft((d) => ({ ...d, config }))}
        />
        <SettingsSelect
          label="lang"
          value={values.lang}
          options={[
            { label: "English (en)", value: "en" },
            { label: "한국어 (ko)", value: "ko" },
          ]}
          onValueChange={(lang) => setDraft((d) => ({ ...d, lang: lang === "ko" ? "ko" : "en" }))}
        />
        <SettingsSwitch
          label="confirm"
          hint="Off: a question that passes the checks goes straight to Dot. On: Paseo asks before every send."
          value={values.confirm === true}
          onValueChange={(confirm) => setDraft((d) => ({ ...d, confirm }))}
        />
        <SettingsAction
          label={settings.saving ? "Saving..." : "Save"}
          hint="A saved change applies to the next new chat session"
          error={settings.saveError ?? undefined}
          actionLabel="Save"
          disabled={settings.saving}
          onPress={() => void settings.save(values, settings.revision)}
        />
      </SettingsCard>
    </SettingsSection>
  );
}
