"""pytest 测试自举配置。

保证测试套件在任何机器（新开发机、CI、Docker、离线环境）都能直接运行，
不依赖宿主机预设的环境变量或本地 config.ini。

注意：这里设置的仅为测试进程内的临时密钥与平台参数，不会写入任何文件，
也不影响真实部署；生产环境仍必须通过环境变量或本地 config.ini 提供真实密钥。
"""

import os

# 无显示环境（服务器 / 容器 / CI）下使用 Qt 离屏平台；本地有桌面环境时不覆盖。
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

# 模板加密密钥：环境未提供时生成进程内临时 Fernet 密钥，
# 避免干净机器上因“模板加密未启用，禁止明文写入”而失败。
if not os.environ.get('CAOS_ENCRYPTION_KEY'):
    from cryptography.fernet import Fernet

    os.environ['CAOS_ENCRYPTION_KEY'] = Fernet.generate_key().decode()


# 测试隔离：绝不把设备名单或防重放 nonce 写入仓库真实 dd / sideUI/dd 目录
import tempfile as _tempfile

_TEST_RUNTIME_DIR = _tempfile.mkdtemp(prefix='caos_test_runtime_')
os.environ.setdefault('CAOS_CLOUD_DEVICES_FILE',
                      os.path.join(_TEST_RUNTIME_DIR, 'cloud_devices.json'))
os.environ.setdefault('CAOS_NONCE_DB',
                      os.path.join(_TEST_RUNTIME_DIR, 'sync_nonces.db'))
# 认知运行时（Mind）账本库同样隔离到进程内临时目录，避免整站导入时在仓库 data 目录留下 mind.db
os.environ.setdefault('CAOS_MIND_DB',
                      os.path.join(_TEST_RUNTIME_DIR, 'mind.db'))


def pytest_sessionfinish(session, exitstatus):
    """测试会话结束时收口 Qt 对象生命周期，避免解释器退出阶段纯虚调用崩溃。

    PySide 内置的 ``PySide::runCleanupFunctions`` 会在 ``atexit`` 中通过
    ``BindingManager::visitAllPyObjects`` 按任意堆遍历顺序销毁仍存活的 Qt C++ 对象；
    若大量 Python 派生的 QWidget/QObject 子类、定时器或全局事件过滤器残留到该阶段，
    先销毁的对象析构时会回调到已半销毁的兄弟包装器，在 ``QObject::~QObject`` 内触发
    ``_purecall``（Windows 表现为 ``abort()`` / 退出码 ``0xC0000409``）。

    这里在 Python 与 Qt 均完整存活时，按受控顺序 ``close()`` + ``deleteLater()`` 并冲刷
    ``DeferredDelete``。只清理顶层控件和非 PySide 包的项目对象，绝不触碰 Qt 自身的
    ``QApplication`` 内部子对象（如 ``QSessionManager``、``QAbstractEventDispatcher``）。
    """
    del session, exitstatus
    try:
        import gc
        import shiboken6
        from PySide6.QtCore import QEvent, QThread, QTimer
        from PySide6.QtWidgets import QApplication
    except Exception:
        return

    app = QApplication.instance()
    if app is None:
        return
    try:
        if not shiboken6.isValid(app):
            return
    except Exception:
        return

    # 纯逻辑测试可能只创建 QCoreApplication（没有 topLevelWidgets / closeAllWindows）
    has_gui_app = isinstance(app, QApplication)
    if has_gui_app:
        try:
            app.closeAllWindows()
        except Exception:
            pass

    for _ in range(3):
        widgets = list(app.topLevelWidgets()) if has_gui_app else []
        for widget in widgets:
            try:
                if not shiboken6.isValid(widget):
                    continue
                widget.close()
                widget.deleteLater()
            except Exception:
                pass
        for child in list(app.children()):
            try:
                if not shiboken6.isValid(child):
                    continue
                mod = type(child).__module__ or ''
                if mod.startswith('PySide6') or mod.startswith('shiboken'):
                    continue
                stop = getattr(child, 'stop', None)
                if callable(stop):
                    try:
                        stop()
                    except Exception:
                        pass
                if isinstance(child, QTimer):
                    child.stop()
                app.removeEventFilter(child)
                child.deleteLater()
            except Exception:
                pass
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        gc.collect()

    # 对仍未挂到 app 树下的活动定时器与线程做非破坏性停止（不直接 delete，避免误伤 Qt 内部对象）
    for obj in gc.get_objects():
        try:
            if isinstance(obj, QTimer):
                if obj.isActive() and shiboken6.isValid(obj):
                    obj.stop()
            elif isinstance(obj, QThread):
                if obj.isRunning() and shiboken6.isValid(obj):
                    obj.quit()
                    obj.wait(1500)
        except Exception:
            pass
    gc.collect()
