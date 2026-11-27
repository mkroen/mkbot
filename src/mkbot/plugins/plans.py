"""目标是角色的一种内置能力，所有轮次仍由主会话调度。"""

from mkbot.domain.errors import AdmissionDenied, Conflict, NotFound
from mkbot.plugins.contracts import Manifest, Plugin, Tool, ToolResult
from mkbot.runtime.commitment_contracts import CommitmentFollowup
from mkbot.runtime.plan_change_contracts import PlanChangeProposal
from mkbot.runtime.planning import PersonalSchedule, PlanOutcome, PlanPromise, PlanProposal


def plans_plugin(plans) -> Plugin:
    async def schedule(context, arguments):
        try:
            result = plans.personal.schedule(context.activity_id, context.invocation_key, arguments)
            return ToolResult(data=result)
        except (AdmissionDenied, Conflict, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def create(context, arguments):
        try:
            item = plans.create(
                arguments, activity_id=context.activity_id, key=context.invocation_key
            )
            return ToolResult(
                data={"id": item["id"], "goal": item["goal"], "due_at": item["due_at"]}
            )
        except (AdmissionDenied, Conflict, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def progress(context, arguments):
        try:
            return ToolResult(data=plans.choose(context.activity_id, arguments))
        except (AdmissionDenied, Conflict, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def promise(context, arguments):
        try:
            item = plans.create(
                arguments, activity_id=context.activity_id, key=context.invocation_key
            )
            return ToolResult(data={"accepted": True, "end_activity": True, "plan_id": item["id"]})
        except (AdmissionDenied, Conflict, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def change(context, arguments):
        try:
            item = plans.changes.propose(
                arguments, activity_id=context.activity_id, key=context.invocation_key
            )
            if item["status"] not in ("pending", "cancelling"):
                return ToolResult(
                    ok=False,
                    error="原变更已结束，不会再次发送",
                    data={"change_id": item["id"], "status": item["status"]},
                )
            return ToolResult(
                data={"accepted": True, "end_activity": True, "change_id": item["id"]}
            )
        except (AdmissionDenied, Conflict, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    async def follow_up(context, arguments):
        try:
            item = plans.k.commitments.follow_up(
                arguments, activity_id=context.activity_id, key=context.invocation_key
            )
            return ToolResult(data={"accepted": True, "end_activity": True, "plan_id": item["id"]})
        except (AdmissionDenied, Conflict, NotFound, ValueError) as exc:
            return ToolResult(ok=False, error=str(exc))

    return Plugin(
        Manifest(
            id="plans",
            name="目标与计划",
            version="0.6.1",
            description="保存长期目标、明确下一步，在未来的活动中继续推进。",
            instructions="create 仅在确有必要时建立目标，已有目标不要反复重建。"
            "目标保留原会话的隐私范围。自己的内部目标只用于自己的活动；"
            "私聊约定只回到对应私聊。未给 due_at 仅记录，不自动运行。"
            "空闲时若想继续 personal_plans 中的事，用 schedule 给原计划排期并说明理由。"
            "plan_step 活动结束时必须使用 progress 报告实际进展，"
            "并选择 continue/pause/completed/cancelled。"
            "continue 需给未来时间和具体下一步。没有实际进展时选择 pause，"
            "不能换名或创建子目标逃避限制。"
            "progress 会结束本轮；delivery_text 可向原会话报告进度或交付成果。"
            "completion_mode 为 evidence/delivered/delivered_evidence 时需要对应依据和回执。"
            "evidence_refs 只能引用本目标或已选入的前置目标的成功观察/产物 tool:编号；"
            "工具回执证明工具报告了结果，不自动证明满足全部语义验收标准。"
            "deadline_at 是截止时间，due_at 是下一次工作时间，两者不能混淆。"
            "promise 向本轮实际参与者作出具体承诺并结束本轮，运行时发送目标、标准和截止时间；"
            "beneficiary_id 使用资料中的平台/用户编号。承诺尚未确认送达时不会自动执行。"
            "上下文刷新后若本轮已有未告知承诺，按原目标、对象、标准和截止时间"
            "再次 promise 会复用记录。"
            "不能仅用 create 或聊天中的一句话冒充已经登记的可跟进承诺。"
            "change 可提出改约或取消并告知，须使用本轮选入的计划和当前 version。"
            "来信提到已有约定时，核对原目标、对象和交付时间。quoted_sources 指向本轮引用的原消息。"
            "多项吻合且无法辨明时先问清。"
            "改约 pending 时原约定仍有效，目标暂停；送达不等于接受。"
            "接受/拒绝来自原会话明确操作或管理员带依据登记，不由你代替对方确认。"
            "文字回复若含糊，请澄清；不能自行宣称对方已经接受。"
            "terms_revision 标明当前约定；progress_terms_revision 或 evidence 的旧版本"
            "只表示以前完成的结果，不能自动当成新版目标已完成。"
            "人物资料的 commitments 记录本会话的约定和明确反馈；送达不代表满意。"
            "follow_up 处理已读取且未解决的 needs_changes 反馈，登记修改目标并结束本轮告知。"
            "它沿用原目标根预算、核对方式和截止时间；需要新截止时再用 change 正式改约。"
            "修改稿已交付后等待对方新的反馈，不继续使用同一条旧反馈重建任务。"
            "不要重建原成果、重复建立修改任务或代替对方提交满意反馈。",
        ),
        (
            Tool(
                "schedule",
                "给 personal_plans 中的原计划排期。接回 self_paused 时用 resume_from 引用新依据。",
                PersonalSchedule,
                schedule,
                effect="local",
            ),
            Tool(
                "follow_up",
                "针对当前明确的修改反馈建立后续任务，沿用原预算并告知对方。",
                CommitmentFollowup,
                follow_up,
                effect="local",
            ),
            Tool(
                "change",
                "向原会话提出改约或取消告知并结束本轮；改约须对方明确接受。",
                PlanChangeProposal,
                change,
                effect="local",
            ),
            Tool(
                "promise",
                "登记并向本轮参与者宣布承诺；终止本轮，收到告知回执后开始跟进。",
                PlanPromise,
                promise,
                effect="local",
            ),
            Tool(
                "create",
                "保存一个目标；继承当前受众、资料来源与根预算。",
                PlanProposal,
                create,
                effect="local",
            ),
            Tool(
                "progress",
                "结束当前计划执行并保存进度及下一步。",
                PlanOutcome,
                progress,
                effect="local",
            ),
        ),
    )
