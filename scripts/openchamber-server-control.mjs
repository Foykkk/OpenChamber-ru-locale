// =============================================================================
// openchamber-server-control.mjs - manual client for the OpenChamber desktop
//   service control protocol (diagnostic tool)
//
// RESPONSIBILITY: connect to the local named pipe openchamber-server-<hash>,
//   run the HMAC handshake with <profile>/run/server.key, and call
//   getServiceStatus or shutdown against the service with the given PID. Prints
//   OPENCHAMBER_SERVICE_OK / OPENCHAMBER_SERVICE_ERROR markers. MUST NOT log
//   protocol payloads or key material (the "Do not log" comment below is
//   deliberate).
// CALLED BY:      nothing in the current flow - the SYNC-side graceful-shutdown
//   approach that used this was rejected on 2026-12-25 (a graceful/WMI worker
//   survived restarts; HEAD's restart-openchamber.ps1 force-kill line won).
//   Kept for manual diagnostics; still listed in ru-fix-exchange.ps1
//   $PublishPaths so both PCs keep it.
// ENTRY POINTS:   node openchamber-server-control.mjs <profileDir> <pid>
//   getServiceStatus|shutdown [--ready]
// KEY OUTPUT:     OPENCHAMBER_SERVICE_OK: <method> pid=<n>; exit codes: 2 for
//   ENOENT/EBUSY/ECONNREFUSED/STARTING (service absent/not ready - retryable),
//   1 for any other error.
// STATE:          reads <profile>/run/server.key (never writes, never logs it).
// INVARIANTS:     handshake is protocol v1 (challenge/nonce/HMAC base64url,
//   timingSafeEqual identity check, PID match); the 3s socket timeout keeps the
//   CLI from hanging forever.
// MAINTENANCE:    any change to the service protocol must update this client in
//   the same commit; `node --check` after edits.
// =============================================================================
import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { readFileSync } from "node:fs";
import { createConnection } from "node:net";
import { join, resolve } from "node:path";
import { createInterface } from "node:readline";

async function request(profile, expectedPid, method, requireReady) {
    const key = readFileSync(join(profile, "run", "server.key"), "utf8").trim();
    if (!key) throw new Error("empty OpenChamber service key");

    // OpenChamber desktop service control protocol v1. Keep the key and proofs in memory.
    const profileHash = createHash("sha256").update(profile).digest("hex").slice(0, 16);
    const socket = createConnection(`\\\\.\\pipe\\openchamber-server-${profileHash}`);
    const lines = createInterface({ input: socket, crlfDelay: Infinity });
    const timer = setTimeout(() => socket.destroy(new Error("service control timed out")), 3000);
    const nonce = randomBytes(24).toString("base64url");
    const proof = (role, challenge) => createHmac("sha256", key).update(`${role}:${challenge}`).digest("base64url");
    const send = (message) => socket.write(`${JSON.stringify(message)}\n`);
    let phase = "challenge";

    try {
        for await (const line of lines) {
            const message = JSON.parse(line);
            if (message.t === "refused") throw new Error("service refused the control connection");
            if (phase === "challenge" && message.t === "challenge") {
                if (!message.observers || typeof message.nonce !== "string") {
                    throw new Error("unsupported service handshake");
                }
                send({ t: "hello", protocol: 1, role: "observer", nonce, proof: proof("client", message.nonce) });
                phase = "welcome";
            } else if (phase === "welcome" && message.t === "welcome") {
                const expected = Buffer.from(proof("server", nonce));
                const received = Buffer.from(typeof message.proof === "string" ? message.proof : "");
                if (expected.length !== received.length || !timingSafeEqual(expected, received)) {
                    throw new Error("service identity verification failed");
                }
                if (message.info?.pid !== expectedPid) throw new Error("local service PID changed");
                if (requireReady && message.info?.state === "starting") {
                    throw Object.assign(new Error("service is starting"), { code: "STARTING" });
                }
                if (requireReady && message.info?.state !== "ready") throw new Error("service is not ready");
                send({ t: "req", id: 1, method, params: null });
                phase = "response";
            } else if (phase === "response" && message.t === "res" && message.id === 1) {
                const confirmed = method === "shutdown" ? message.value === true : message.value?.pid === expectedPid;
                if (!message.ok || !confirmed) throw new Error(`service did not confirm ${method}`);
                return;
            }
        }
        throw new Error("service closed the control connection before acknowledging the request");
    } finally {
        clearTimeout(timer);
        lines.close();
        socket.destroy();
    }
}

try {
    const [profile, pid, method, option] = process.argv.slice(2);
    if (!profile || !/^[1-9]\d*$/.test(pid) || !["getServiceStatus", "shutdown"].includes(method)) {
        throw new Error("expected profile directory, service PID and getServiceStatus or shutdown");
    }
    await request(resolve(profile), Number(pid), method, option === "--ready");
    console.log(`OPENCHAMBER_SERVICE_OK: ${method} pid=${pid}`);
} catch (error) {
    // Do not log protocol payloads or unexpected parser messages.
    console.error(`OPENCHAMBER_SERVICE_ERROR: ${error instanceof SyntaxError ? "invalid control message" : error.message}`);
    process.exitCode = ["ENOENT", "EBUSY", "ECONNREFUSED", "STARTING"].includes(error.code) ? 2 : 1;
}
