/* Externalized page script (strict script-src CSP compliant). */
function toggleMysqlFields() {
    const mysql = document.getElementById('backendMysql').checked;
    document.getElementById('mysqlFields').style.display = mysql ? '' : 'none';
    document.getElementById('testBtn').style.display = mysql ? '' : 'none';
}
document.querySelectorAll('input[name="db_backend"]').forEach(function (el) {
    el.addEventListener('change', toggleMysqlFields);
});
toggleMysqlFields();
