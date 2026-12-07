class BudgetExceeded(Exception):
    """The next live call would go over budget. The task suspends."""


class BudgetedJournal(StepJournal):
    def __init__(self, conn, task_id, start_seq, policy, granted=0):
        super().__init__(conn, task_id, start_seq)
        self.step_start = start_seq          # entries after this are this step's
        self.policy = policy                 # from the manifest
        self.granted = granted               # extra calls a person allowed

    def call(self, kind, request, fn):
        if kind == "model" and self.seq + 1 not in self.recorded:
            self.check()                     # only live calls spend money
        return super().call(kind, request, fn)

    def check(self):
        in_step, in_task = self.conn.execute(
            "SELECT count(*) FILTER (WHERE seq > %s), count(*)"
            "  FROM step_journal WHERE task_id = %s AND kind = 'model'",
            (self.step_start, self.task_id)).fetchone()
        p = self.policy
        if in_step >= p["max_model_calls_per_step"]:
            raise BudgetExceeded("step", in_step)
        if in_task >= p["max_model_calls_per_task"] + self.granted:
            raise BudgetExceeded("task", in_task)
