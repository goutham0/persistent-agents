// Checks that the Java versions of Algorithms 1.1, 3.1, and 4.1 (with the
// policies of 4.2) behave as the book says: each one is interrupted the way a
// crash would interrupt it, then resumed, and the test checks what ran twice
// and what did not. Plain Java, no test framework.
//
//   java -cp "out;libs/*" ListingsTest <jdbc-url> schema.sql

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Statement;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.Function;

public final class ListingsTest {
    private static int failures = 0;

    private static void check(boolean ok, String what) {
        System.out.println((ok ? "PASS  " : "FAIL  ") + what);
        if (!ok) failures++;
    }

    public static void main(String[] args) throws Exception {
        String url = args.length > 0 ? args[0]
                : "jdbc:postgresql://127.0.0.1:5432/booktest?user=postgres";
        Path schema = Path.of(args.length > 1 ? args[1] : "schema.sql");

        testCheckpointedLoop();
        try (Connection conn = DriverManager.getConnection(url)) {
            try (Statement st = conn.createStatement()) {
                st.execute(Files.readString(schema));
            }
            testStepJournal(conn);
            testEffectLedger(conn);
        }
        System.out.println(failures == 0 ? "ALL PASSED" : failures + " FAILED");
        System.exit(failures == 0 ? 0 : 1);
    }

    // ---- Algorithm 1.1 (CheckpointedLoop.java) ------------------------------

    static final class Crash extends RuntimeException {
        Crash() { super("simulated crash"); }
    }

    static final class FakeAgent extends CheckpointedAgent {
        final Map<String, Integer> calls = new HashMap<>();
        final String crashAt;
        int plans = 0;

        FakeAgent(String crashAt) { this.crashAt = crashAt; }

        @Override
        List<String> makePlan(String goal) {
            plans++;
            return List.of("fetch", "assess", "summarize", "alert");
        }

        @Override
        String doStep(String step, List<String> notes) {
            calls.merge(step, 1, Integer::sum);
            if (step.equals(crashAt)) throw new Crash();
            return step + " done after " + notes.size() + " notes";
        }
    }

    static void testCheckpointedLoop() throws IOException {
        Path dir = Files.createTempDirectory("listing-1-3");
        FakeAgent first = new FakeAgent("summarize");
        try {
            first.run("task-1", "watch competitor pricing", new CheckpointStore(dir));
            check(false, "Algorithm 1.1: the first run stops at the simulated crash");
        } catch (Crash e) {
            check(first.plans == 1, "Algorithm 1.1: the first run plans once and stops at the simulated crash");
        }

        // A new process: a fresh agent object and store, the same directory.
        FakeAgent second = new FakeAgent(null);
        AgentState done = second.run("task-1", "watch competitor pricing", new CheckpointStore(dir));
        check(done.done() && done.notes().size() == 4, "Algorithm 1.1: the resumed run finishes all four steps");
        check(second.plans == 0, "Algorithm 1.1: the resumed run reuses the saved plan instead of planning again");
        check(!second.calls.containsKey("fetch") && !second.calls.containsKey("assess"),
                "Algorithm 1.1: steps finished before the crash are not run again");
        check(second.calls.getOrDefault("summarize", 0) == 1, "Algorithm 1.1: the step that crashed runs once more");

        Optional<AgentState> reloaded = new CheckpointStore(dir).load("task-1");
        check(reloaded.isPresent() && reloaded.get().equals(done),
                "Algorithm 1.1: the checkpoint file reads back as an equal record");
        check(Files.notExists(dir.resolve("task-1.tmp")), "Algorithm 1.1: no temporary file is left behind");
    }

    // ---- Algorithm 3.1 (StepJournal.java) -----------------------------------

    record Fetch(String url, int attempt) {}

    record Ask(String question, String context) {}

    static void testStepJournal(Connection conn) throws Exception {
        AtomicInteger live = new AtomicInteger();
        Function<JsonNode, JsonNode> model = request -> {
            int n = live.incrementAndGet();
            ObjectNode out = JsonNodeFactory.instance.objectNode();
            out.put("answer", "answer #" + n);       // a different answer every time
            out.set("request", request);
            return out;
        };

        StepJournal j1 = new StepJournal(conn, "t-journal", 0);
        JsonNode a1 = j1.call("tool", new Fetch("https://example.com/pricing", 1), model);
        JsonNode a2 = j1.call("model", new Ask("Does this change matter?", "pricing page"), model);
        check(live.get() == 2 && j1.seq() == 2, "Algorithm 3.1: two live calls are journaled as seq 1 and 2");

        // The process dies; the task resumes from a checkpoint taken at seq 0.
        StepJournal j2 = new StepJournal(conn, "t-journal", 0);
        JsonNode r1 = j2.call("tool", new Fetch("https://example.com/pricing", 1), model);
        JsonNode r2 = j2.call("model", new Ask("Does this change matter?", "pricing page"), model);
        check(live.get() == 2, "Algorithm 3.1: replayed calls are answered from the journal, not the model");
        check(r1.equals(a1) && r2.equals(a2), "Algorithm 3.1: replayed answers equal the original answers");
        JsonNode a3 = j2.call("model", new Ask("Summarize the change", "pricing page"), model);
        check(live.get() == 3 && j2.seq() == 3, "Algorithm 3.1: the first call past the journal goes live as seq 3");

        StepJournal j3 = new StepJournal(conn, "t-journal", 0);
        try {
            j3.call("tool", new Fetch("https://example.com/other", 1), model);
            check(false, "Algorithm 3.1: a different request on replay raises ReplayDivergence");
        } catch (StepJournal.ReplayDivergence e) {
            check(live.get() == 3, "Algorithm 3.1: a different request on replay raises ReplayDivergence");
        }

        StepJournal j4 = new StepJournal(conn, "t-journal", 2);
        JsonNode r3 = j4.call("model", new Ask("Summarize the change", "pricing page"), model);
        check(r3.equals(a3) && live.get() == 3, "Algorithm 3.1: a journal opened at seq 2 replays only seq 3");

        String once = StepJournal.JSON.writeValueAsString(new Ask("q", "c"));
        String twice = StepJournal.JSON.writeValueAsString(new Ask("q", "c"));
        check(once.equals(twice), "Algorithm 3.1: the same request always serializes to the same JSON");
        System.out.println("      a record serializes as " + once);
        Map<String, Integer> unordered = new HashMap<>(Map.of("zeta", 1, "alpha", 2, "mid", 3));
        System.out.println("      a map serializes as " + StepJournal.JSON.writeValueAsString(unordered));
    }

    // ---- Algorithms 4.1 and 4.2 (EffectLedger.java) -------------------------

    static void testEffectLedger(Connection conn) throws Exception {
        Map<String, Integer> sends = new HashMap<>();
        EffectLedger.Sender ok = (payload, key) -> {
            sends.merge(key, 1, Integer::sum);
            return JsonNodeFactory.instance.objectNode().put("message_id", "m-" + key);
        };
        EffectLedger.Sender rejects = (payload, key) -> {
            sends.merge(key, 1, Integer::sum);
            throw new EffectLedger.PermanentException("channel archived");
        };
        EffectLedger ledger = new EffectLedger(conn, "t-ledger");
        ObjectNode payload = JsonNodeFactory.instance.objectNode().put("text", "Acme raised prices");
        var resend = EffectLedger.OnDoubt.RESEND;
        var hold = EffectLedger.OnDoubt.HOLD;

        JsonNode first = ledger.perform("k7", "post_alert", payload, ok, true, resend);
        JsonNode again = ledger.perform("k7", "post_alert", payload, ok, true, resend);
        check(sends.get("k7") == 1 && again.equals(first),
                "Algorithm 4.1: a done effect is not sent again; the stored outcome is returned");
        check("done".equals(status(conn, "k7")), "Algorithm 4.1: the effect is recorded as done");

        // A crash after the intent was written and before the outcome was.
        intend(conn, "k8");
        ledger.perform("k8", "post_alert", payload, ok, true, resend);
        check(sends.get("k8") == 1 && "done".equals(status(conn, "k8")),
                "Algorithm 4.2: an effect in doubt at a keyed receiver is resent with the same key");

        intend(conn, "k9");
        try {
            ledger.perform("k9", "post_alert", payload, ok, false, hold);
            check(false, "Algorithm 4.2: an effect in doubt at an unkeyed receiver is held");
        } catch (EffectLedger.EffectBlockedException e) {
            check(!sends.containsKey("k9") && "unknown".equals(status(conn, "k9")),
                    "Algorithm 4.2: an effect in doubt at an unkeyed receiver is held, not resent");
        }
        try {
            ledger.perform("k9", "post_alert", payload, ok, false, hold);
            check(false, "Algorithm 4.2: a held effect stays blocked");
        } catch (EffectLedger.EffectBlockedException e) {
            check(!sends.containsKey("k9"), "Algorithm 4.2: a held effect stays blocked until a person settles it");
        }

        intend(conn, "k10");
        ledger.perform("k10", "post_alert", payload, ok, false, resend);
        check(sends.get("k10") == 1 && "done".equals(status(conn, "k10")),
                "Algorithm 4.2: with RESEND, an effect in doubt at an unkeyed receiver is sent again");

        try {
            ledger.perform("k11", "post_alert", payload, rejects, true, resend);
            check(false, "Algorithm 4.1: a permanent error is raised to the caller");
        } catch (EffectLedger.PermanentException e) {
            check("failed".equals(status(conn, "k11")), "Algorithm 4.1: a permanent error marks the effect failed");
        }
        try {
            ledger.perform("k11", "post_alert", payload, ok, true, resend);
            check(false, "Algorithm 4.1: a failed effect is not retried");
        } catch (EffectLedger.EffectBlockedException e) {
            check(sends.get("k11") == 1, "Algorithm 4.1: a failed effect is not retried");
        }

        intend(conn, "k12");
        try (PreparedStatement ps = conn.prepareStatement(
                "UPDATE effects SET status = 'compensated' WHERE effect_key = 'k12'")) {
            ps.executeUpdate();
        }
        try {
            ledger.perform("k12", "post_alert", payload, ok, true, resend);
            check(false, "Algorithm 4.1: a compensated effect is not sent again");
        } catch (EffectLedger.EffectBlockedException e) {
            check(!sends.containsKey("k12") && "compensated".equals(status(conn, "k12")),
                    "Algorithm 4.1: a compensated effect is not sent again");
        }
    }

    private static String status(Connection conn, String key) throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement(
                "SELECT status FROM effects WHERE effect_key = ?")) {
            ps.setString(1, key);
            try (ResultSet rs = ps.executeQuery()) {
                return rs.next() ? rs.getString(1) : null;
            }
        }
    }

    private static void intend(Connection conn, String key) throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement(
                "INSERT INTO effects (effect_key, task_id, action, payload, status)"
                + " VALUES (?, 't-ledger', 'post_alert', '{\"text\": \"Acme raised prices\"}', 'intended')")) {
            ps.setString(1, key);
            ps.executeUpdate();
        }
    }
}
