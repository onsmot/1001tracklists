import type {
	AuthStatus,
	VpsHealthReport,
} from "../../../../contracts/types.ts";
import { apiFetch, setAuthToken } from "./client.ts";

export async function fetchVpsHealth(): Promise<VpsHealthReport> {
	return apiFetch<VpsHealthReport>("/api/health", {
		method: "GET",
		skipAuthRedirect: true,
	});
}

export async function fetchAuthStatus(): Promise<AuthStatus> {
	return apiFetch<AuthStatus>("/api/auth/status", {
		method: "GET",
		skipAuthRedirect: true,
	});
}

export async function setupAdminPassword(
	password: string,
): Promise<{ token: string; expiresAt: string; mode: string }> {
	const res = await apiFetch<{
		token: string;
		expiresAt: string;
		mode: string;
	}>("/api/auth/setup", {
		method: "POST",
		body: JSON.stringify({ password }),
		skipAuthRedirect: true,
	});
	setAuthToken(res.token);
	return res;
}

export async function loginAdmin(
	password: string,
): Promise<{ token: string; expiresAt: string; mode: string }> {
	const res = await apiFetch<{
		token: string;
		expiresAt: string;
		mode: string;
	}>("/api/auth/login", {
		method: "POST",
		body: JSON.stringify({ password }),
		skipAuthRedirect: true,
	});
	setAuthToken(res.token);
	return res;
}

export async function logoutAdmin(): Promise<void> {
	await apiFetch("/api/auth/logout", {
		method: "POST",
		skipAuthRedirect: true,
	}).catch((err) => {
		console.debug("logoutAdmin request failed:", err);
	});
	setAuthToken("");
}
