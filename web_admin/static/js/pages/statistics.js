/* Externalized page script (strict script-src CSP compliant). */
const __DS_8b02f459 = (typeof document !== 'undefined' && document.currentScript) ? document.currentScript.dataset : Object.create(null);
function __J_8b02f459(k) { return __DS_8b02f459[k] === undefined ? '' : __DS_8b02f459[k]; }
    function toggleCustomDate() {
        var range = document.getElementById('time_range').value;
        var custom = document.getElementById('custom_dates');
        if (range === 'custom') {
            custom.style.display = 'flex';
            custom.style.setProperty('display', 'flex', 'important');
        } else {
            custom.style.display = 'none';
            custom.style.setProperty('display', 'none', 'important');
        }
    }
    
    // Init on load
    toggleCustomDate();

    // 图表配色跟随当前主题令牌
    const cssTokens = getComputedStyle(document.documentElement);
    const accent = cssTokens.getPropertyValue('--accent').trim() || '#22d3ee';
    const successColor = cssTokens.getPropertyValue('--success').trim() || '#2fe0a8';
    const dangerColor = cssTokens.getPropertyValue('--danger').trim() || '#ff6b80';
    const gridColor = cssTokens.getPropertyValue('--border').trim() || 'rgba(140,190,230,.13)';
    const mutedColor = cssTokens.getPropertyValue('--muted').trim() || '#6f869d';
    const dimColor = cssTokens.getPropertyValue('--text-dim').trim() || '#a6b9cc';

    function hexToRgba(hex, alpha) {
        const m = hex.replace('#', '');
        if (m.length !== 6) return hex;
        const r = parseInt(m.slice(0, 2), 16);
        const g = parseInt(m.slice(2, 4), 16);
        const b = parseInt(m.slice(4, 6), 16);
        return 'rgba(' + r + ',' + g + ',' + b + ',' + alpha + ')';
    }

    Chart.defaults.font.family = cssTokens.getPropertyValue('--font-sans').trim() || 'Inter, "Segoe UI", sans-serif';
    Chart.defaults.font.size = 11.5;
    Chart.defaults.color = mutedColor;

    // Attendance Chart
    const ctxAttendance = document.getElementById('attendanceChart').getContext('2d');
    const attendanceChart = new Chart(ctxAttendance, {
        type: 'line',
        data: {
            labels: JSON.parse(__J_8b02f459('p0')),
            datasets: [{
                label: '每日考勤人数',
                data: JSON.parse(__J_8b02f459('p1')),
                borderColor: accent,
                borderWidth: 2,
                backgroundColor: hexToRgba(accent, 0.08),
                pointBackgroundColor: accent,
                pointBorderColor: 'transparent',
                pointRadius: 3.5,
                pointHoverRadius: 5,
                tension: 0.35,
                fill: true
            }]
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            plugins: {
                legend: {
                    position: 'top',
                    align: 'end',
                    labels: {
                        usePointStyle: true,
                        pointStyle: 'line',
                        boxWidth: 18,
                        boxHeight: 6,
                        padding: 18,
                        color: dimColor
                    }
                },
                tooltip: {
                    backgroundColor: 'rgba(8, 14, 24, 0.92)',
                    borderColor: gridColor,
                    borderWidth: 1,
                    padding: 10,
                    cornerRadius: 10,
                    titleColor: dimColor,
                    bodyColor: dimColor,
                    displayColors: false
                }
            },
            scales: {
                x: {
                    grid: { color: gridColor, drawTicks: false },
                    border: { display: false },
                    ticks: { color: mutedColor, maxRotation: 0, padding: 8 }
                },
                y: {
                    beginAtZero: true,
                    grid: { color: gridColor, drawTicks: false },
                    border: { display: false },
                    ticks: { stepSize: 1, color: mutedColor, padding: 8 }
                }
            }
        }
    });

    // Access Chart
    const accessCanvas = document.getElementById('accessChart');
    if (accessCanvas) {
        const ctxAccess = accessCanvas.getContext('2d');
        const accessChart = new Chart(ctxAccess, {
            type: 'doughnut',
            data: {
                labels: ['允许通行', '拒绝/黑名单'],
                datasets: [{
                    data: [Number(__J_8b02f459('p2')), Number(__J_8b02f459('p3'))],
                    backgroundColor: [successColor, dangerColor],
                    borderColor: 'transparent',
                    borderWidth: 2,
                    hoverOffset: 6,
                    spacing: 2
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                cutout: '64%',
                plugins: {
                    legend: {
                        position: 'bottom',
                        labels: {
                            usePointStyle: true,
                            pointStyle: 'circle',
                            boxWidth: 7,
                            boxHeight: 7,
                            padding: 14,
                            color: dimColor
                        }
                    },
                    tooltip: {
                        backgroundColor: 'rgba(8, 14, 24, 0.92)',
                        borderColor: gridColor,
                        borderWidth: 1,
                        padding: 10,
                        cornerRadius: 10,
                        titleColor: dimColor,
                        bodyColor: dimColor,
                        displayColors: false
                    }
                }
            }
        });
    }
