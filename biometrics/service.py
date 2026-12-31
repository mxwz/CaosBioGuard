"""多模态业务服务层：注册 / 验证 / 多因子认证。

UI、Web API、手机端、小程序都只调用这一层，避免各端各写一套质量门控与阈值逻辑。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .fusion import FusionPolicy, FusionResult, fuse
from .liveness import FacePadGate, LivenessPolicy
from .registry import BiometricRegistry
from .store import BioTemplateStore
from .types import BioSample, BioTemplate, MatchResult, QualityReport

logger = logging.getLogger(__name__)


@dataclass
class EnrollResult:
    ok: bool
    subject: str
    modality: str
    quality: float = 0.0
    samples: int = 0
    template_bytes: int = 0
    issues: List[str] = field(default_factory=list)
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            'ok': self.ok, 'subject': self.subject, 'modality': self.modality,
            'quality': round(self.quality, 3), 'samples': self.samples,
            'template_bytes': self.template_bytes, 'issues': self.issues, 'detail': self.detail,
        }


class BiometricService:
    def __init__(self, registry: Optional[BiometricRegistry] = None,
                 store: Optional[BioTemplateStore] = None,
                 liveness_policy: Optional[LivenessPolicy] = None,
                 config_manager: Any = None):
        self.registry = registry or BiometricRegistry(config_manager=config_manager)
        self.store = store
        self.config_manager = config_manager
        self.liveness_policy = liveness_policy or LivenessPolicy()
        self.pad_gate: Optional[FacePadGate] = self._build_default_gate()
        self._sync_face_gate()
        # 指纹性能优化配置（默认启用优化；可显式配置回退旧路径）
        try:
            from .fingerprint_perf import load_perf_config
            self.fingerprint_perf = load_perf_config(config_manager)
            fp_engine = self.registry.resolve('fingerprint')
            if hasattr(fp_engine, 'configure_perf'):
                fp_engine.configure_perf(
                    fast_quality=bool(self.fingerprint_perf.get('fingerprint_fast_quality', True)),
                    fast_compare=bool(self.fingerprint_perf.get('fingerprint_fast_compare', True)),
                )
        except Exception:
            self.fingerprint_perf = {}
        self._fp_sdk_warned = False

    def _build_default_gate(self) -> FacePadGate:
        from .liveness import FaceLivenessDetector
        from .pad_iic import load_default_pad_model
        # 服务层可能收到单张图片，因此单帧也能给出结论；Kiosk 连续视频仍使用自己的多帧 Gate。
        policy = replace(self.liveness_policy, consecutive=1)
        return FacePadGate(FaceLivenessDetector(load_default_pad_model(), policy), policy)

    def _sync_face_gate(self) -> None:
        try:
            self.registry.resolve('face').set_pad_gate(self.pad_gate)
        except Exception:
            pass

    def attach_pad_model(self, model: Any) -> FacePadGate:
        from .liveness import FaceLivenessDetector
        policy = replace(self.liveness_policy, consecutive=1)
        self.pad_gate = FacePadGate(FaceLivenessDetector(model, policy), policy)
        self._sync_face_gate()
        return self.pad_gate

    # ------------------------------------------------------------------
    def enroll(self, subject: str, modality: str, samples: Sequence[BioSample],
               device_id: str = 'admin', min_samples: int = 1,
               min_quality: float = 0.45, use_liveness: bool = False,
               replace_lower_quality: bool = True) -> EnrollResult:
        engine = self.registry.resolve(modality)
        if not samples:
            return EnrollResult(False, subject, modality, issues=['没有采集样本'])
        if use_liveness:
            lr = engine.liveness(samples[0])
            if not lr.passed:
                return EnrollResult(False, subject, modality, issues=['活体未通过: ' + '；'.join(lr.reasons)],
                                    detail={'liveness': lr.to_dict()})

        templates: List[BioTemplate] = []
        issues: List[str] = []
        if modality == 'fingerprint':
            for sample in samples:
                self._attach_sdk_template(sample)
        for sample in samples:
            if hasattr(engine, 'quality_and_extract'):
                report, tpl = engine.quality_and_extract(sample)
                if not report.passed or report.score < min_quality:
                    issues.extend(report.issues or [f'质量分 {report.score:.2f} 低于 {min_quality}'])
                    continue
                if tpl is None:
                    issues.append('特征提取失败: 质量分析未产生可用模板')
                    continue
                templates.append(tpl)
                continue
            report: QualityReport = engine.quality(sample)
            if not report.passed or report.score < min_quality:
                issues.extend(report.issues or [f'质量分 {report.score:.2f} 低于 {min_quality}'])
                continue
            try:
                templates.append(engine.extract(sample))
            except Exception as exc:
                issues.append(f'特征提取失败: {exc}')
        if len(templates) < min_samples:
            return EnrollResult(False, subject, modality, issues=issues or ['合格样本不足'],
                                detail={'accepted': len(templates)})

        final = engine.aggregate(templates) if len(templates) > 1 else templates[0]
        if getattr(engine, 'policy', '') == 'fusion' and hasattr(engine, 'extract_all') and self.store:
            chosen = next((sample for sample in samples if engine.quality(sample).passed), None)
            if chosen is not None:
                backend_templates = engine.extract_all(chosen)
                saved_backends = []
                total_bytes = 0
                for backend_template in backend_templates:
                    backend_name = backend_template.meta.get('backend', 'model')
                    if self.store.save(subject, backend_template, device_id, backend=backend_name,
                                       replace_lower_quality=replace_lower_quality):
                        saved_backends.append(backend_name)
                    total_bytes += backend_template.size_bytes()
                return EnrollResult(
                    ok=True, subject=subject, modality=modality,
                    quality=float(final.quality), samples=len(backend_templates),
                    template_bytes=total_bytes, issues=issues,
                    detail={'backends': saved_backends, 'fusion': True},
                )
        if self.store is not None:
            saved = self.store.save(subject, final, device_id=device_id,
                                    replace_lower_quality=replace_lower_quality)
            if not saved:
                issues.append('已有更高质量模板，本次未覆盖')
                return EnrollResult(
                    ok=False, subject=subject, modality=modality,
                    quality=final.quality, samples=len(templates),
                    template_bytes=final.size_bytes(), issues=issues,
                    detail={'samples_used': len(templates), 'accepted': len(templates), 'saved': False},
                )
        detail: Dict[str, Any] = {'samples_used': len(templates), 'accepted': len(templates), 'saved': True}
        if modality == 'fingerprint' and final.meta.get('finger_slot'):
            detail['finger_slot'] = final.meta.get('finger_slot')
        if modality == 'signature' and final.meta.get('channels'):
            detail['channels'] = final.meta.get('channels')
            detail['dynamic'] = bool(final.meta.get('dynamic'))
        return EnrollResult(
            ok=True, subject=subject, modality=modality,
            quality=final.quality, samples=len(templates),
            template_bytes=final.size_bytes(), issues=issues,
            detail=detail,
        )

    # ------------------------------------------------------------------
    def _guard_liveness(self, modality: str, sample: BioSample) -> tuple[bool, dict]:
        engine = self.registry.resolve(modality)
        try:
            report = engine.liveness(sample)
        except Exception as exc:
            return False, {'mode': 'error', 'error': str(exc)}
        return bool(report.passed), report.to_dict()

    def _attach_sdk_template(self, sample: BioSample) -> None:
        """录入指纹时（若厂商 SDK 可用）缓存一份 SDK 模板到样本 meta，供可选 SDK 比对后端使用。"""
        try:
            if not isinstance(getattr(sample, 'meta', None), dict):
                sample.meta = {}
            if sample.meta.get('sdk_template_b64'):
                return
            if getattr(sample, 'kind', '') != 'image':
                return
            from . import fingerprint_sdk
            if not fingerprint_sdk.available():
                return
            tpl = fingerprint_sdk.extract_from_bgr(sample.data)
            if tpl:
                sample.meta['sdk_template_b64'] = fingerprint_sdk.b64encode_template(tpl)
        except Exception:
            return

    def _sdk_match_available_for_fingerprint(self) -> bool:
        try:
            from . import fingerprint_sdk
            if fingerprint_sdk.active_match_backend() != 'sdk':
                return False
            if not fingerprint_sdk.available():
                if not self._fp_sdk_warned:
                    logger.warning('指纹采集器已配置厂商 SDK 比对，但 SDK 不可用，回退本机算法: %s',
                                   fingerprint_sdk.last_error())
                    self._fp_sdk_warned = True
                return False
            return True
        except Exception:
            return False

    def _probe_sdk_template(self, sample: BioSample) -> Optional[bytes]:
        try:
            if isinstance(getattr(sample, 'meta', None), dict):
                raw = sample.meta.get('sdk_template_b64')
                if raw:
                    from . import fingerprint_sdk
                    tpl = fingerprint_sdk.b64decode_template(str(raw))
                    if tpl:
                        return tpl
            from . import fingerprint_sdk
            if getattr(sample, 'kind', '') == 'image':
                return fingerprint_sdk.extract_from_bgr(sample.data)
        except Exception:
            return None
        return None

    def _match_fingerprint_sdk(self, sample: BioSample, device_id: Optional[str],
                               candidates: Optional[Sequence[tuple[str, BioTemplate]]],
                               threshold: Optional[float],
                               for_device: Optional[str]) -> Optional[MatchResult]:
        """厂商 SDK 比对（1:1/1:N）；没有任何可用 SDK 模板时返回 None 以回退本机算法。"""
        try:
            from . import fingerprint_sdk
            from .device_scope import meta_allows_device
        except Exception:
            return None
        probe_sdk = self._probe_sdk_template(sample)
        if not probe_sdk:
            return None
        pool: Sequence[tuple[str, BioTemplate]]
        if candidates is not None:
            pool = list(candidates)
        else:
            if self.store is None:
                return None
            pool = self.store.gallery('fingerprint', device_id, backend=None, for_device=for_device) or []
        if not pool:
            return None
        sdk_threshold = 0.05  # 厂商 VERIFY_THRESHOLD=50 / 1000
        th = float(threshold) if threshold is not None else sdk_threshold
        best_by_subject: Dict[str, float] = {}
        sdk_pool = []
        for subj, tmpl in pool:
            meta = getattr(tmpl, 'meta', {}) or {}
            if for_device and not meta_allows_device(meta, for_device):
                continue
            raw = meta.get('sdk_template_b64')
            tpl_sdk = fingerprint_sdk.b64decode_template(str(raw)) if raw else None
            if not tpl_sdk:
                # 1:N 模板池中只要混有尚未缓存 SDK 模板的旧指纹（或该人其它旧手指），
                # SDK 池就无法覆盖全部候选——整体回退本机算法，避免旧模板用户被漏识。
                return None
            sdk_pool.append((subj, tpl_sdk))
        if not sdk_pool:
            return None
        for subj, tpl_sdk in sdk_pool:
            raw_score = fingerprint_sdk.verify(probe_sdk, tpl_sdk)
            if raw_score < 0:
                continue
            score = max(0.0, min(1.0, float(raw_score) / 1000.0))
            if score > best_by_subject.get(subj, -1.0):
                best_by_subject[subj] = score
        ranked = sorted(best_by_subject.items(), key=lambda kv: kv[1], reverse=True)
        if not ranked:
            return MatchResult('fingerprint', 0.0, th, False,
                               details={'backend': 'vendor_sdk', 'fallback_reason': 'SDK 比对无有效结果'})
        best_subj, best_score = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else 0.0
        margin = max(0.0, best_score - second)
        passed = bool(best_score >= th and (len(ranked) == 1 or margin >= 0.04))
        details = {
            'backend': 'vendor_sdk',
            'sdk_threshold': int(round(sdk_threshold * 1000)),
            'sdk_score': int(round(best_score * 1000)),
            'candidates_sdk': len(ranked),
            'margin': round(margin, 4),
        }
        return MatchResult('fingerprint', best_score, th, passed,
                           subject=best_subj if passed else '', margin=margin, details=details)

    def match_one(self, modality: str, sample: BioSample, device_id: Optional[str] = None,
                  candidates: Optional[Sequence[tuple[str, BioTemplate]]] = None,
                  threshold: Optional[float] = None, require_liveness: bool = True,
                  for_device: Optional[str] = None) -> MatchResult:
        from .device_scope import meta_allows_device
        if candidates is not None and for_device:
            candidates = [(subj, t) for subj, t in candidates
                          if meta_allows_device(getattr(t, 'meta', {}), for_device)]
        engine = self.registry.resolve(modality)
        use_fast = bool(hasattr(engine, 'quality_and_extract') and getattr(engine, 'fast_quality', False))
        probe: Optional[BioTemplate] = None
        if use_fast:
            report, probe = engine.quality_and_extract(sample)
            if not report.passed:
                return MatchResult(modality, 0.0, threshold or engine.threshold, False,
                                   details={'quality': report.to_dict(), 'reason': '质量门控未通过'})
            live_ok, live_detail = (True, {})
            if require_liveness:
                if hasattr(engine, 'liveness_from_report'):
                    lr = engine.liveness_from_report(report)
                    live_ok, live_detail = bool(lr.passed), lr.to_dict()
                else:
                    live_ok, live_detail = self._guard_liveness(modality, sample)
                if not live_ok:
                    return MatchResult(modality, 0.0, threshold or engine.threshold, False,
                                       details={'quality': report.to_dict(), 'liveness': live_detail,
                                                'reason': '活体未通过'})
        else:
            report = engine.quality(sample)
            if not report.passed:
                return MatchResult(modality, 0.0, threshold or engine.threshold, False,
                                   details={'quality': report.to_dict(), 'reason': '质量门控未通过'})
            live_ok, live_detail = (True, {})
            if require_liveness:
                live_ok, live_detail = self._guard_liveness(modality, sample)
                if not live_ok:
                    return MatchResult(modality, 0.0, threshold or engine.threshold, False,
                                       details={'liveness': live_detail, 'reason': '活体未通过'})
        # 指纹可选厂商 SDK 比对（需采集器注册参数 match_backend=sdk 且模板已缓存 SDK 模板；否则回退本机算法）
        if modality == 'fingerprint' and self._sdk_match_available_for_fingerprint():
            sdk_res = self._match_fingerprint_sdk(sample, device_id, candidates, threshold, for_device)
            if sdk_res is not None:
                sdk_res.quality = float(probe.quality) if probe is not None else float(report.score)
                sdk_res.details = dict(sdk_res.details or {}, quality=report.to_dict(), liveness=live_detail)
                return sdk_res
        if probe is None:
            try:
                probe = engine.extract(sample)
                if candidates and getattr(engine, 'policy', '') == 'fusion':
                    backend = candidates[0][1].meta.get('backend')
                    if backend:
                        probe = replace(probe, meta=dict(probe.meta, backend=backend))
            except Exception as exc:
                return MatchResult(modality, 0.0, threshold or engine.threshold, False,
                                   details={'reason': f'特征提取失败: {exc}'})

        sig_pool: Optional[List[tuple[str, BioTemplate]]] = None
        if candidates is None:
            if self.store is None:
                raise ValueError('未配置模板库，且未提供候选模板')
            if modality == 'signature':
                # 签名命中后还要用同一批模板计算 compare_detail 与个人阈值，只查库/解密一次并复用
                from .base import TemplateGallery
                sig_pool = self.store.gallery(modality, device_id, backend=probe.meta.get('backend'),
                                              for_device=for_device)
                if not sig_pool:
                    result = MatchResult(modality, 0.0, threshold or engine.threshold, False, '')
                else:
                    result = TemplateGallery(sig_pool).match(
                        probe, engine.compare, threshold or engine.threshold, margin_threshold=0.05)
            else:
                result = self.store.locate_gallery(modality, engine, probe, device_id, threshold,
                                                   for_device=for_device)
        else:
            from .base import TemplateGallery
            result = TemplateGallery(candidates).match(probe, engine.compare,
                                                       threshold or engine.threshold, margin_threshold=0.04)
        result.quality = probe.quality
        result.details = dict(result.details or {}, quality=report.to_dict(), liveness=live_detail)
        if modality == 'signature' and result.subject:
            try:
                base_engine = engine
                seen_e = set()
                while hasattr(base_engine, 'model') and id(base_engine) not in seen_e:
                    seen_e.add(id(base_engine))
                    base_engine = base_engine.model
                if hasattr(base_engine, 'compare_detail'):
                    pool: List[tuple[str, BioTemplate]] = []
                    if candidates is not None:
                        pool = list(candidates)
                    elif sig_pool is not None:
                        pool = sig_pool
                    elif self.store is not None:
                        pool = self.store.gallery(modality, device_id,
                                                  backend=probe.meta.get('backend') or None)
                    matched_tmpl = next((t for subj, t in pool if subj == result.subject), None)
                    if matched_tmpl is not None:
                        comparison = base_engine.compare_detail(probe, matched_tmpl)
                        result.details['comparison'] = comparison
                        result.details['style_feedback'] = list(comparison.get('feedback') or [])
                        result.details['matched_channel'] = comparison.get('matched_channel', '')
                        result.details['cross_channel'] = bool(comparison.get('cross_channel', False))
                        # 个人化自适应阈值：仅对签名且基准自一致可靠时微调，跨通道绝不放宽，
                        # 并始终保留 1:N 第二名 margin 防误放行门控。
                        if hasattr(base_engine, 'personal_threshold'):
                            base_th = float(result.threshold)
                            p_th = float(base_engine.personal_threshold(
                                matched_tmpl, base_threshold=base_th,
                                allow_relax=not comparison.get('cross_channel')))
                            margin_thr = 0.05 if candidates is None else 0.04
                            margin_ok = bool(result.margin >= margin_thr)
                            result.details['base_threshold'] = round(base_th, 4)
                            result.details['personal_threshold'] = round(p_th, 4)
                            result.details['personal_threshold_applied'] = bool(abs(p_th - base_th) > 1e-6)
                            result.threshold = p_th
                            result.passed = bool(float(result.score) >= p_th and margin_ok)
            except Exception as exc:
                result.details['style_feedback_error'] = str(exc)
        return result

    # ------------------------------------------------------------------
    def verify_subject(self, subject: str, samples: Dict[str, BioSample],
                       policy: Optional[FusionPolicy] = None, device_id: Optional[str] = None,
                       require_liveness: bool = True) -> dict:
        """多因子认证：必须明确是「验证某个已声明身份」，逐模态与该用户模板比对后融合。"""
        if self.store is None:
            raise ValueError('verify_subject 需要模板库')
        results: List[MatchResult] = []
        liveness_all = True
        per_modality = {}
        for modality, sample in samples.items():
            engine = self.registry.resolve(modality)
            if modality == 'fingerprint':
                # 同一人可录入多根手指（每根手指一行独立模板）：逐根比对后取最高分，
                # 任意一根已录入手指通过即视为该模态通过；缺指/未录入该手指自然不得分。
                backend_templates = self.store.load_all(subject, modality, device_id)
            elif getattr(engine, 'policy', '') == 'fusion':
                backend_templates = [
                    tmpl for backend in ('model', 'sdk')
                    if (tmpl := self.store.load(subject, modality, device_id, backend=backend)) is not None
                ]
            else:
                backend_templates = [self.store.load(subject, modality, device_id)]
            if not backend_templates:
                per_modality[modality] = {'error': '该用户未注册此模态'}
                if (policy or FusionPolicy()).rule == 'all':
                    liveness_all = False
                continue
            ok, detail = self._guard_liveness(modality, sample) if require_liveness else (True, {})
            per_modality[modality] = {'liveness': detail}
            if not ok:
                liveness_all = False
                continue
            if modality == 'fingerprint':
                r = self.match_one(modality, sample, device_id,
                                   candidates=[(subject, tmpl) for tmpl in backend_templates],
                                   require_liveness=False)
                r.subject = subject
                results.append(r)
                per_modality[modality].update(r.to_dict())
                continue
            backend_results = []
            for tmpl in backend_templates:
                r = self.match_one(modality, sample, device_id, candidates=[(subject, tmpl)],
                                   require_liveness=False)
                r.subject = subject
                backend_results.append(r)
            if len(backend_results) > 1:
                r = MatchResult(
                    modality=modality,
                    score=float(sum(x.score for x in backend_results) / len(backend_results)),
                    threshold=float(sum(x.threshold for x in backend_results) / len(backend_results)),
                    passed=all(x.passed for x in backend_results), subject=subject,
                    details={'backend_results': [x.to_dict() for x in backend_results]},
                )
            else:
                r = backend_results[0]
            results.append(r)
            per_modality[modality].update(r.to_dict())
        fusion = fuse(results, policy or FusionPolicy(rule='all'), liveness_ok=liveness_all)
        return {
            'subject': subject,
            'passed': fusion.passed,
            'fusion': fusion.to_dict(),
            'modalities': per_modality,
            'results': [r.to_dict() for r in results],
        }

    # ------------------------------------------------------------------
    def verify_1n(self, modality: str, sample: BioSample, device_id: Optional[str] = None,
                  threshold: Optional[float] = None, require_liveness: bool = True) -> dict:
        result = self.match_one(modality, sample, device_id, threshold=threshold,
                               require_liveness=require_liveness)
        return {'passed': result.passed, 'match': result.to_dict()}

    def stats(self) -> Dict[str, Any]:
        return {
            'registry': self.registry.specs(),
            'vendor_backends': self.registry.vendor_registry.describe()
            if getattr(self.registry, 'vendor_registry', None) else None,
            'store': self.store.stats() if self.store else None,
            'liveness': self.liveness_policy.to_dict(),
            'pad_model': bool(self.pad_gate and self.pad_gate.detector.has_model),
        }
