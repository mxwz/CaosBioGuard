/* Externalized page script (strict script-src CSP compliant). */
const __DS_b06e4b44 = (typeof document !== 'undefined' && document.currentScript) ? document.currentScript.dataset : Object.create(null);
function __J_b06e4b44(k) { return __DS_b06e4b44[k] === undefined ? '' : __DS_b06e4b44[k]; }
    function previewImage(input, previewId, placeholderId) {
        if (input.files && input.files[0]) {
            var reader = new FileReader();
            reader.onload = function(e) {
                var preview = document.getElementById(previewId);
                var placeholder = document.getElementById(placeholderId);
                preview.src = e.target.result;
                preview.style.display = 'block';
                placeholder.style.display = 'none';
            }
            reader.readAsDataURL(input.files[0]);
        }
    }

    function resetSearch() {
        document.getElementById('searchImage').value = '';
        document.getElementById('searchPreview').src = '';
        document.getElementById('searchPreview').style.display = 'none';
        document.getElementById('searchPlaceholder').style.display = 'block';
        document.getElementById('searchResult').style.display = 'none';
        document.getElementById('searchError').style.display = 'none';
    }

    function searchFace() {
        var file = document.getElementById('searchImage').files[0];
        if (!file) {
            alert('请先上传一张人脸照片！');
            return;
        }

        var formData = new FormData();
        formData.append('image', file);

        document.getElementById('searchLoading').style.display = 'block';
        document.getElementById('searchResult').style.display = 'none';
        document.getElementById('searchError').style.display = 'none';
        document.getElementById('searchBtn').disabled = true;

        fetch(__J_b06e4b44('p0'), {
            method: 'POST',
            body: formData
        })
        .then(response => response.json())
        .then(data => {
            document.getElementById('searchLoading').style.display = 'none';
            document.getElementById('searchBtn').disabled = false;

            if (data.success) {
                document.getElementById('searchResultImg').src = data.image_url;
                document.getElementById('searchResultName').innerText = data.name;
                document.getElementById('searchResultDevice').innerText = '设备：' + (data.device_id === 'admin' ? '全局 (admin)' : data.device_id);
                document.getElementById('searchResultSimilarity').innerText = '匹配度 ' + (data.similarity * 100).toFixed(2) + '%';

                var info = [];
                info.push('名单：' + (data.list_type === 'white' ? '白名单' : '黑名单'));
                info.push('分组：' + data.groups);
                if (data.is_admin) info.push('管理员');
                for (var k in data.metadata) {
                    if (k === 'is_admin') continue;
                    var v = data.metadata[k];
                    if (!v) continue;
                    var label = k.replace(/^(company|community)_/, '');
                    info.push(label + '：' + v);
                }
                document.getElementById('searchResultInfo').innerHTML = info.map(function(s) {
                    return '<span class="badge bg-light text-dark me-1 mb-1">' + s + '</span>';
                }).join('');
                document.getElementById('searchResult').style.display = 'block';
            } else {
                document.getElementById('searchError').style.display = 'block';
                document.getElementById('searchErrorMessage').innerText = data.message || '搜索失败，请重试';
            }
        })
        .catch(error => {
            console.error('Error:', error);
            document.getElementById('searchLoading').style.display = 'none';
            document.getElementById('searchBtn').disabled = false;
            document.getElementById('searchError').style.display = 'block';
            document.getElementById('searchErrorMessage').innerText = '网络或服务器错误，请检查控制台日志';
        });
    }

    function resetForm() {
        document.getElementById('compareForm').reset();
        document.getElementById('preview1').src = '';
        document.getElementById('preview1').style.display = 'none';
        document.getElementById('placeholder1').style.display = 'block';
        
        document.getElementById('preview2').src = '';
        document.getElementById('preview2').style.display = 'none';
        document.getElementById('placeholder2').style.display = 'block';
        
        document.getElementById('resultSection').style.display = 'none';
    }

    function compareFaces() {
        var file1 = document.getElementById('image1').files[0];
        var file2 = document.getElementById('image2').files[0];

        if (!file1 || !file2) {
            alert('请先上传两张需要比对的图片！');
            return;
        }

        var formData = new FormData();
        formData.append('image1', file1);
        formData.append('image2', file2);

        // Show loading state
        document.getElementById('resultSection').style.display = 'block';
        document.getElementById('loadingSpinner').style.display = 'block';
        document.getElementById('resultContent').style.display = 'none';
        document.getElementById('errorContent').style.display = 'none';
        document.getElementById('compareBtn').disabled = true;

        fetch(__J_b06e4b44('p1'), {
            method: 'POST',
            body: formData
        })
        .then(response => response.json())
        .then(data => {
            document.getElementById('loadingSpinner').style.display = 'none';
            document.getElementById('compareBtn').disabled = false;

            if (data.success) {
                document.getElementById('resultContent').style.display = 'block';
                
                // Update text and styling based on match
                var matchStatus = document.getElementById('matchStatus');
                if (data.is_match) {
                    matchStatus.innerHTML = '<i class="fas fa-check-circle text-success"></i> 匹配成功，是同一人';
                    matchStatus.className = 'display-6 mb-3 text-success';
                } else {
                    matchStatus.innerHTML = '<i class="fas fa-times-circle text-danger"></i> 匹配失败，不是同一人';
                    matchStatus.className = 'display-6 mb-3 text-danger';
                }

                document.getElementById('similarityScore').innerText = data.similarity.toFixed(4);
                document.getElementById('thresholdValue').innerText = data.threshold.toFixed(2);
            } else {
                document.getElementById('errorContent').style.display = 'block';
                document.getElementById('errorMessage').innerText = data.message || '比对失败，请重试';
            }
        })
        .catch(error => {
            console.error('Error:', error);
            document.getElementById('loadingSpinner').style.display = 'none';
            document.getElementById('compareBtn').disabled = false;
            document.getElementById('errorContent').style.display = 'block';
            document.getElementById('errorMessage').innerText = '网络或服务器错误，请检查控制台日志';
        });
    }
