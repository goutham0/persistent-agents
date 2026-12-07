// The effect ledger in Java: Algorithm 4.1, with the resend and hold policies
// of Algorithm 4.2 for an effect left in doubt (Sect. 4.4).

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.IOException;
import java.sql.*;

public final class EffectLedger {
    public enum OnDoubt { RESEND, HOLD }

    public interface Sender {
        JsonNode send(JsonNode payload, String idempotencyKey) throws IOException;
    }
    public static class PermanentException extends IOException {
        public PermanentException(String message) { super(message); }
    }
    public static class EffectBlockedException extends RuntimeException {
        public EffectBlockedException(String message) { super(message); }
    }

    private static final ObjectMapper JSON = new ObjectMapper();
    private final Connection conn;                   // autocommit
    private final String taskId;

    public EffectLedger(Connection conn, String taskId) {
        this.conn = conn;
        this.taskId = taskId;
    }

    public JsonNode perform(String key, String action, JsonNode payload, Sender sender,
                            boolean keyed, OnDoubt onDoubt) throws SQLException, IOException {
        String status = null, outcome = null;
        try (PreparedStatement ps = conn.prepareStatement(
                "SELECT status, outcome::text FROM effects WHERE effect_key = ?")) {
            ps.setString(1, key);
            try (ResultSet rs = ps.executeQuery()) {
                if (rs.next()) { status = rs.getString(1); outcome = rs.getString(2); }
            }
        }
        if ("done".equals(status)) return JSON.readTree(outcome);
        if ("failed".equals(status) || "unknown".equals(status)
                || "compensated".equals(status))
            throw new EffectBlockedException(key + " is " + status);
        if (status == null) {
            write("INSERT INTO effects (effect_key, task_id, action, payload, status)"
                + " VALUES (?, ?, ?, ?::jsonb, 'intended')",
                  key, taskId, action, payload.toString());
        } else if (!keyed && onDoubt == OnDoubt.HOLD) {
            settle(key, "unknown", null);
            throw new EffectBlockedException(key + " is in doubt; held for review");
        }
        JsonNode result;
        try {
            result = sender.send(payload, key);
        } catch (PermanentException e) {
            settle(key, "failed", JSON.createObjectNode().put("error", e.getMessage()).toString());
            throw e;
        }
        settle(key, "done", result.toString());
        return result;
    }

    private void settle(String key, String status, String outcomeJson) throws SQLException {
        write("UPDATE effects SET status = ?, outcome = ?::jsonb, updated_at = now()"
            + " WHERE effect_key = ?", status, outcomeJson, key);
    }

    private void write(String sql, String... args) throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            for (int i = 0; i < args.length; i++) ps.setString(i + 1, args[i]);
            ps.executeUpdate();
        }
    }
}
