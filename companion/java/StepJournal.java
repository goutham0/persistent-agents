// The step journal in Java: Algorithm 3.1, the journaled call (Sect. 3.4).

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.MapperFeature;
import com.fasterxml.jackson.databind.SerializationFeature;
import com.fasterxml.jackson.databind.json.JsonMapper;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.sql.Connection;
import java.sql.SQLException;
import java.util.HashMap;
import java.util.HexFormat;
import java.util.Map;
import java.util.function.Function;

public final class StepJournal {
    static final JsonMapper JSON = JsonMapper.builder()
            .enable(MapperFeature.SORT_PROPERTIES_ALPHABETICALLY)
            .enable(SerializationFeature.ORDER_MAP_ENTRIES_BY_KEYS)
            .build();

    record Recorded(String requestHash, JsonNode response) {}

    public static final class ReplayDivergence extends RuntimeException {
        ReplayDivergence(String taskId, int seq) {
            super("task " + taskId + " asked a different question at seq " + seq);
        }
    }

    private final Connection conn;
    private final String taskId;
    private final Map<Integer, Recorded> recorded = new HashMap<>();
    private int seq;

    public StepJournal(Connection conn, String taskId, int startSeq)
            throws SQLException, JsonProcessingException {
        this.conn = conn;
        this.taskId = taskId;
        this.seq = startSeq;
        try (var ps = conn.prepareStatement(
                "SELECT seq, request_hash, response::text FROM step_journal"
                + " WHERE task_id = ? AND seq > ? ORDER BY seq")) {
            ps.setString(1, taskId);
            ps.setInt(2, startSeq);
            try (var rs = ps.executeQuery()) {
                while (rs.next()) {
                    recorded.put(rs.getInt(1), new Recorded(
                            rs.getString(2), JSON.readTree(rs.getString(3))));
                }
            }
        }
    }

    public JsonNode call(String kind, Record request,
                         Function<JsonNode, JsonNode> fn)
            throws SQLException, JsonProcessingException {
        seq++;
        String hash = sha256(JSON.writeValueAsString(request));
        Recorded r = recorded.remove(seq);
        if (r != null) {                         // replay
            if (!r.requestHash().equals(hash)) {
                throw new ReplayDivergence(taskId, seq);
            }
            return r.response();
        }
        JsonNode response = fn.apply(JSON.valueToTree(request));   // live
        try (var ps = conn.prepareStatement(
                "INSERT INTO step_journal (task_id, seq, kind, request_hash, response)"
                + " VALUES (?, ?, ?, ?, ?::jsonb)")) {
            ps.setString(1, taskId);
            ps.setInt(2, seq);
            ps.setString(3, kind);
            ps.setString(4, hash);
            ps.setString(5, JSON.writeValueAsString(response));
            ps.executeUpdate();
        }
        return response;
    }

    public int seq() {
        return seq;
    }

    static String sha256(String text) {
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256")
                    .digest(text.getBytes(StandardCharsets.UTF_8));
            return HexFormat.of().formatHex(digest);
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);  // every JVM ships SHA-256
        }
    }
}
