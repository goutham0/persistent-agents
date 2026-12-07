// Algorithm 1.1, the checkpointed research loop (Sect. 1.6), in Java. The
// store writes each task's state to a JSON file, replaced atomically, where
// the book's experiment commits one SQLite row per task. run() is a method of
// CheckpointedAgent, with the two model calls (MakePlan and DoStep) left
// abstract so a test or a real agent can fill them in.

import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.IOException;
import java.nio.file.*;
import java.util.*;

record AgentState(String taskId, String goal, List<String> plan,
                  int step, List<String> notes) {

    AgentState advance(String result) {
        var updated = new ArrayList<>(notes);
        updated.add(result);
        return new AgentState(taskId, goal, plan, step + 1, List.copyOf(updated));
    }

    boolean done() {
        return step >= plan.size();
    }
}

final class CheckpointStore {
    private final Path dir;
    private final ObjectMapper json = new ObjectMapper();

    CheckpointStore(Path dir) throws IOException {
        this.dir = Files.createDirectories(dir);
    }

    void save(AgentState state) throws IOException {
        Path tmp = dir.resolve(state.taskId() + ".tmp");
        json.writeValue(tmp.toFile(), state);
        Files.move(tmp, dir.resolve(state.taskId() + ".json"),
                StandardCopyOption.REPLACE_EXISTING,
                StandardCopyOption.ATOMIC_MOVE);
    }

    Optional<AgentState> load(String taskId) throws IOException {
        Path file = dir.resolve(taskId + ".json");
        if (Files.notExists(file)) {
            return Optional.empty();
        }
        return Optional.of(json.readValue(file.toFile(), AgentState.class));
    }
}

abstract class CheckpointedAgent {
    abstract List<String> makePlan(String goal);

    abstract String doStep(String step, List<String> notes);

    AgentState run(String taskId, String goal, CheckpointStore store) throws IOException {
        AgentState state = store.load(taskId)
                .orElseGet(() -> new AgentState(taskId, goal, makePlan(goal), 0, List.of()));
        store.save(state);

        while (!state.done()) {
            String result = doStep(state.plan().get(state.step()), state.notes());
            state = state.advance(result);
            store.save(state);
        }
        return state;
    }
}
