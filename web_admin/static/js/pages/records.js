/* Externalized page script (strict script-src CSP compliant). */
    function toggleCustomDate() {
        var range = document.getElementById('time_range').value;
        var customDiv = document.getElementById('customDateContainer');
        if (range === 'custom') {
            customDiv.style.display = 'block';
        } else {
            customDiv.style.display = 'none';
        }
    }
    
    // Init state
    document.addEventListener('DOMContentLoaded', function() {
        toggleCustomDate();
    });

    function manualSync() {
        if (!confirm('确定要手动触发同步吗？')) return;
        
        fetch('/api/sync_now', {
            method: 'POST'
        })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                alert('同步成功');
                location.reload();
            } else {
                alert('同步失败: ' + data.message);
            }
        })
        .catch(error => {
            alert('请求错误: ' + error);
        });
    }

    function confirmClear() {
        if (confirm('确定要清空所有日志吗？')) {
            return confirm('此操作不可撤销，且将删除所有历史记录。请再次确认是否继续？');
        }
        return false;
    }
