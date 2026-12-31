"""ZKTeco Live 20R / Live 10R 指纹采集器驱动（拔插式采集器内置驱动）。

- 设备发现：复用 ``biometrics.hardware._zkteco_fingerprint_devices``（Linux 读 sysfs；
  Windows 走 PnP ``VID_1B55&PID_0120/0124``），纯 USB，不占串口；
- 实际采集：在独立子进程里调用 ``live20r/capture_one.py``（原生 SDK 崩溃不影响主程序）；
  Linux 走 libzkfpcap+libzkfinger10（已实测），Windows 走 libzkfp.dll 的 ZKFPM_* 高层接口；
- 多设备区分：设备 key 优先用 USB 序列号（``usb:<serial>``），Windows 无序列号时用
  PnP InstanceId；采集时按序列号/总线地址定位，序列号不可用时退回驱动参数 ``device_index``。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from .base import CollectorDevice, CollectorDriver, CollectorParam


def _device_key(raw: Dict[str, Any], index: int) -> str:
    serial = str(raw.get('serial') or '').strip()
    if serial:
        return f'usb:{serial}'[:80]
    iid = str(raw.get('instance_id') or '').strip()
    if iid:
        return f'pnp:{iid}'[:120]
    node = str(raw.get('node') or '').strip()
    if node:
        return f'node:{node}'[:80]
    return f'idx:{index}'


class ZKTecoLive20RDriver(CollectorDriver):
    driver_id = 'zkteco_live20r'
    display_name = 'ZKTeco Live 20R / Live 10R（ZKFinger 10）'
    vendor = 'ZKTeco'
    description = ('熵基 USB 指纹采集器：500dpi、300×400 8bit 灰度、模板 ≤2048 字节。'
                   'Linux 使用 ZKFinger 10 .so 双库后端，Windows 使用官方 libzkfp.dll ZKFPM 接口。')
    params = (
        CollectorParam(
            'timeout_sec', '等待手指超时', kind='int', default=15, minimum=5, maximum=30,
            help='按下手指的等待时间（秒），超时后本次采集失败可重试。'),
        CollectorParam(
            'capture_mode', '取像模式', kind='select', default='0',
            options=(('0', '探测模式（默认）'), ('1', '流模式')),
            help='SDK 取像模式（参数码 5）：探测模式按需取帧最省资源；流模式连续出图，个别固件更跟手。'),
        CollectorParam(
            'device_index', '设备序号（兜底）', kind='int', default=0, minimum=0, maximum=7,
            help='当采集器没有序列号/总线地址可定位时按 SDK 设备序号选择（多台同型号时从 0 开始）。'),
        CollectorParam(
            'match_backend', '指纹比对后端（是否使用厂商 SDK 比对）', kind='select', default='local',
            options=(('local', '本机 OpenCV 细节点算法（默认，兼容已有模板）'),
                     ('sdk', '厂商 SDK 算法（Live 20R 较快，需重新录入以缓存 SDK 模板）')),
            help='选择 sdk 后验指优先用厂商 ZKFinger 算法在主机 CPU 上比对（实测比本机算法快，'
                 '并非传感器芯片内部硬件比对）；需新录入/重新录入指纹保存 SDK 模板，'
                 '已有无 SDK 模板的旧指纹会自动回退本机算法。'),
    )

    def ready(self) -> Tuple[bool, str]:
        try:
            from biometrics import fingerprint_capture as fc
            return fc.driver_status()
        except Exception as exc:  # noqa: BLE001
            return False, f'ZKTeco 驱动自检异常：{exc}'

    def probe_devices(self) -> List[CollectorDevice]:
        from biometrics import hardware as hw

        raw_list = hw._zkteco_fingerprint_devices() or []
        out: List[CollectorDevice] = []
        for i, raw in enumerate(raw_list):
            if not isinstance(raw, dict):
                continue
            model = str(raw.get('model') or 'Live20R')
            pid = str(raw.get('pid') or '0120')
            vid = str(raw.get('vid') or '1b55')
            serial = str(raw.get('serial') or '').strip()
            node = str(raw.get('node') or '').strip()
            iid = str(raw.get('instance_id') or '').strip()
            if not serial and iid:
                tail = iid.split('\\')[-1]
                if len(tail) >= 4 and '&' not in tail:
                    serial = tail
            accessible = raw.get('node_accessible')
            status = str(raw.get('status') or '')
            online = True
            notes: List[str] = []
            if accessible is False:
                online = False
                notes.append('USB 节点无读写权限（需安装 udev 规则 90-zkfinger.rules）')
            if status and status.upper() != 'OK':
                online = False
                notes.append(f'Windows 设备状态 {status}')
            parts = [f'USB {vid}:{pid}']
            if serial:
                parts.append(f'序列号 {serial}')
            if node:
                parts.append(f'节点 {node}')
            if raw.get('speed'):
                parts.append(f'Speed {raw["speed"]}Mbps')
            detail = ' · '.join(parts)
            if notes:
                detail += '；' + '；'.join(notes)
            name = f'ZKTeco {model}'
            if serial:
                name += f' · SN {serial}'
            elif iid:
                name += f' · {iid}'
            out.append(CollectorDevice(
                key=_device_key(raw, i),
                driver_id=self.driver_id,
                name=name,
                vendor=self.vendor,
                model=model,
                serial=serial,
                location=node or iid or 'USB',
                online=online,
                detail=detail,
                address={
                    'vid': vid, 'pid': pid, 'serial': serial,
                    'busnum': raw.get('busnum'), 'devnum': raw.get('devnum'),
                    'node': node, 'instance_id': iid,
                },
            ))
        return out

    def capture(self, collector: Dict[str, Any], timeout: float,
                params: Dict[str, Any], raw_out: Optional[str] = None) -> Dict[str, Any]:
        from biometrics import fingerprint_capture as fc

        args: List[str] = []
        key = str(collector.get('device_key') or '')
        serial = ''
        if key.startswith('usb:'):
            serial = key[4:]
        elif key.startswith('pnp:'):
            # PnP InstanceId 末尾一段通常就是序列号（如 USB\VID_1B55&PID_0120\1972264802971）
            tail = key.split('\\')[-1]
            if len(tail) >= 4 and '&' not in tail:
                serial = tail
        if serial:
            args += ['--serial', serial]
        else:
            try:
                idx = int(params.get('device_index', 0))
            except (TypeError, ValueError):
                idx = 0
            args += ['--index', str(max(0, min(7, idx)))]
        mode = str(params.get('capture_mode', '0') or '0')
        if mode not in ('', '0'):
            args += ['--mode', mode]
        return fc.run_capture_subprocess(
            args, timeout=float(timeout), raw_out=raw_out, include_lib_dir=True)
