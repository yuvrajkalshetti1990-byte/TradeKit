/** Automation / Settings domain API surface (UI_ARCHITECTURE §2/§4). */
import { getRaw, postJson, putJson } from "./http";

export const getAutomationStatusRaw = () => getRaw("/api/v1/automation/status");
export const getAutomationSettingsRaw = () => getRaw("/api/v1/automation/settings");
export const saveAutomationSettings = (body: unknown) => putJson("/api/v1/automation/settings", body);
export const triggerStrikeMasterManual = (body: unknown) => postJson("/api/v1/automation/strike-master/manual", body);
