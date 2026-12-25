from typing import Any, Dict, List, Mapping


class DeterministicDiagnosisReporter:
    def build_evidence_sections(self, correlation: Mapping[str, Any], scope: Mapping[str, Any] | None = None) -> Dict[str, Any]:
        facts = correlation.get("facts") if isinstance(correlation, Mapping) else []
        inferences = correlation.get("inferences") if isinstance(correlation, Mapping) else []
        unresolved = correlation.get("unresolved_items") if isinstance(correlation, Mapping) else []
        facts = facts if isinstance(facts, list) else []
        inferences = inferences if isinstance(inferences, list) else []
        unresolved = unresolved if isinstance(unresolved, list) else []
        scope_key = str((scope or {}).get("scope_key") or "")
        inference_texts = [
            str(item.get("text") or "")[:600]
            for item in inferences
            if isinstance(item, Mapping) and str(item.get("text") or "").strip()
        ]
        confidence_values = [
            int(item.get("confidence") or 0)
            for item in inferences
            if isinstance(item, Mapping) and type(item.get("confidence", 0)) is int
        ]
        confidence = max(confidence_values, default=0)
        if inference_texts:
            root_cause = inference_texts[0]
            summary = f"Authoritative evidence was correlated for {scope_key or 'the diagnosis scope'}."
        elif facts:
            root_cause = "Authoritative facts are available, but no supported root cause is established."
            summary = "Authoritative evidence was collected without a confirmed root cause."
        else:
            root_cause = "No authoritative evidence is available to support a root cause."
            summary = "The report remains evidence-limited."
        recommendations = self._optimization_recommendations(inferences)
        if unresolved:
            recommendations.insert(0, "Collect the missing authoritative evidence before confirming a root cause.")
        elif not recommendations:
            recommendations.append("Review the correlated evidence window and confirm the supported hypothesis.")
        next_actions = (
            ["Resolve each unresolved evidence item before taking a high-impact action."]
            if unresolved
            else ["Compare the next evidence snapshot with this report before changing service configuration."]
        )
        return {
            "summary": summary[:1200],
            "root_cause": root_cause[:1200],
            "confidence": max(0, min(100, confidence)),
            "inferences": inference_texts[:20],
            "recommendations": recommendations,
            "next_actions": next_actions,
        }

    @staticmethod
    def _optimization_recommendations(inferences: List[Any]) -> List[str]:
        recommendations_by_hypothesis = {
            "business_thread_hotspot": "优先优化已定位的热点业务方法，检查无界循环、重复计算、序列化和缓存命中率，并用短时 profiler 对比优化前后 CPU 占用。",
            "lock_spin_or_contention": "检查热点线程共享锁、CAS 自旋和线程池竞争，缩小临界区并降低共享状态写入频率。",
            "gc_cpu_pressure": "结合 GC 日志和对象分配速率检查堆容量、晋升压力与大对象分配，先降低分配速率再评估 JVM 参数调整。",
            "traffic_or_queue_growth": "核对流量、队列积压和线程池饱和度，优先限流或削峰，并按实际吞吐校准线程池与下游容量。",
        }
        result = []
        for item in inferences:
            if not isinstance(item, Mapping):
                continue
            if int(item.get("confidence") or 0) <= 0:
                continue
            supporting = item.get("supporting_evidence_ids")
            contradicting = item.get("contradicting_evidence_ids")
            if contradicting and not supporting:
                continue
            hypothesis_id = str(item.get("hypothesis_id") or "").strip()
            recommendation = recommendations_by_hypothesis.get(hypothesis_id)
            if recommendation and recommendation not in result:
                result.append(recommendation)
        return result

    def build_content(self, analysis: Dict[str, Any], reason: str = "") -> str:
        problem = analysis.get("problem") or {}
        service_key = problem.get("service_key") or {}
        symptom = analysis.get("symptom") or {}
        intent = analysis.get("intent") or {}
        hypotheses = analysis.get("hypotheses") or []
        first_hypothesis = hypotheses[0] if hypotheses else {}
        symptom_type = symptom.get("type") or "unknown"
        steps = self._steps_for_symptom(symptom_type)
        evidence = first_hypothesis.get("required_evidence") or self._default_evidence(symptom_type)

        lines = [
            "## 智能诊断结果（本地规则）",
            "",
        ]
        if reason:
            lines.extend([
                f"> {reason}",
                "",
            ])

        lines.extend([
            "### 识别结论",
            f"- 服务：`{self._service_scope(service_key)}`",
            f"- 症状：{self._symptom_label(symptom_type)}（置信度 {symptom.get('confidence', 0)}%）",
            f"- 意图：{self._intent_label(intent.get('type'))}",
            f"- 初步假设：{first_hypothesis.get('title') or '需要先采集低风险快照'}",
            "",
            "### 建议下一步",
        ])
        lines.extend([f"{index}. {step}" for index, step in enumerate(steps, 1)])
        lines.extend([
            "",
            "### 需要采集的证据",
        ])
        lines.extend([f"- `{item}`" for item in evidence])
        lines.extend([
            "",
            "### 安全边界",
            "- 当前结果不会自动执行 Arthas / MCP / kubectl 命令。",
            "- 涉及 heapdump、profiler、批量采样等高成本动作前，需要用户确认。",
        ])
        return "\n".join(lines)

    def _service_scope(self, service_key: Dict[str, Any]) -> str:
        cluster = service_key.get("cluster_name") or "unknown-cluster"
        namespace = service_key.get("namespace") or "default"
        service_name = service_key.get("service_name") or "unknown-service"
        return f"{cluster}/{namespace}/{service_name}"

    def _symptom_label(self, symptom_type: str) -> str:
        return {
            "cpu_high": "CPU 飙高",
            "application_slow": "接口响应慢",
            "memory_oom": "内存异常",
            "gc_pressure": "GC 异常",
            "thread_deadlock": "线程异常",
            "unknown": "未知症状",
        }.get(symptom_type, symptom_type.replace("_", " "))

    def _intent_label(self, intent_type: str) -> str:
        return {
            "root_cause_analysis": "根因定位",
        }.get(intent_type or "", intent_type or "待确认")

    def _steps_for_symptom(self, symptom_type: str) -> List[str]:
        plans = {
            "cpu_high": [
                "先执行 `dashboard` 确认 JVM CPU、GC、线程整体状态。",
                "执行 `thread -n 5` 定位最耗 CPU 的热点线程。",
                "对热点线程执行 `thread <id>` 查看完整栈，判断是否业务循环、锁竞争或 GC 线程。",
                "如热点不稳定，再进行短时 profiler 采样并保存火焰图证据。",
            ],
            "application_slow": [
                "先确认 Pod CPU、内存、线程池是否有明显饱和。",
                "使用 `trace` 缩小慢请求耗时方法，优先选择低流量窗口。",
                "使用 `watch` 观察关键入参与返回值，验证是否下游依赖或数据量异常。",
                "沉淀慢调用链路、耗时方法和复现条件，形成诊断案例。",
            ],
            "memory_oom": [
                "先执行 `dashboard` 和内存概览确认堆、非堆、GC 压力。",
                "低风险查看对象增长趋势，避免直接在高峰期 heapdump。",
                "必要时经确认后执行 heapdump，并记录 dump 文件路径与触发条件。",
                "结合类加载、缓存、集合大小和最近发布变更判断泄漏来源。",
            ],
            "gc_pressure": [
                "先执行 `dashboard` 观察 GC 次数、耗时和堆使用曲线。",
                "检查 GC 日志或 JVM 参数，确认收集器与堆大小配置。",
                "关联流量、对象分配峰值和 Full GC 时间点。",
                "输出调参建议前先保留 GC 日志与内存快照证据。",
            ],
            "thread_deadlock": [
                "执行 `thread` 查看线程状态分布。",
                "执行 `thread --state BLOCKED` 或死锁检测命令定位阻塞链。",
                "对关键线程抓取完整栈，确认锁对象、等待资源和业务入口。",
                "若存在死锁，先输出隔离与止血建议，再沉淀案例。",
            ],
            "unknown": [
                "先采集低风险快照：`dashboard`、`thread`、Pod CPU/内存指标。",
                "补充问题发生时间、服务名、接口、发布批次和影响范围。",
                "根据快照结果再选择 CPU、慢请求、内存、GC 或线程诊断路径。",
                "不要直接执行高成本命令，先建立证据链。",
            ],
        }
        return plans.get(symptom_type, plans["unknown"])

    def _default_evidence(self, symptom_type: str) -> List[str]:
        return {
            "cpu_high": ["jvm.dashboard", "thread.top"],
            "application_slow": ["trace", "watch"],
            "memory_oom": ["jvm.memory", "heap.summary"],
            "gc_pressure": ["jvm.gc", "dashboard"],
            "thread_deadlock": ["thread", "thread.deadlock"],
            "unknown": ["dashboard", "pod.metrics"],
        }.get(symptom_type, ["dashboard", "pod.metrics"])
