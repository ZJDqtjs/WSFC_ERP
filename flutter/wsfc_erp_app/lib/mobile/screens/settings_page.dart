import 'package:file_picker/file_picker.dart';
import 'package:flutter/material.dart';

import '../../services/api_service.dart';
import '../mobile_style.dart';
import '../widgets/mobile_page.dart';
import '../widgets/parts.dart';

/// 移动端「设置」页：分仓切换、备份 / 恢复、批量导入、自动出库摘要。
class SettingsPage extends StatefulWidget {
  const SettingsPage({super.key});

  @override
  State<SettingsPage> createState() => _SettingsPageState();
}

class _SettingsPageState extends State<SettingsPage> {
  List<Map<String, dynamic>> _warehouses = [];
  List<dynamic> _backups = [];
  Map<String, dynamic> _jst = const {};
  bool _loading = true;
  String? _error;
  bool _busy = false;

  @override
  void initState() {
    super.initState();
    _load();
  }

  static String _s(dynamic v) => v?.toString() ?? '';

  void _toast(String msg, {bool error = false}) {
    if (!mounted) return;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(
      content: Text(msg),
      backgroundColor: error ? Colors.red.shade600 : null,
    ));
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final res = await Future.wait([
        ApiService.warehouses(),
        ApiService.backups(),
        ApiService.jstSettings(),
      ]);
      if (!mounted) return;
      setState(() {
        _warehouses = [
          for (final w in ((res[0]['warehouses'] as List?) ?? const []))
            if (w is Map) w.cast<String, dynamic>(),
        ];
        _backups = ((res[1]['backups'] as List?) ?? const []);
        _jst = (res[2] as Map).cast<String, dynamic>();
        _loading = false;
      });
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _error = e.message;
        _loading = false;
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final wh = (_jst['warehouse'] is Map) ? (_jst['warehouse'] as Map) : const {};
    final nextRuns = (_jst['next_runs'] as List?) ?? const [];
    return MobilePage(
      title: '设置',
      back: true,
      onRefresh: _load,
      body: SingleChildScrollView(
        physics: const AlwaysScrollableScrollPhysics(),
        padding: const EdgeInsets.fromLTRB(14, 10, 14, 28),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            if (_loading)
              const Center(
                  child: Padding(padding: EdgeInsets.all(24), child: CircularProgressIndicator())),
            if (_error != null)
              Padding(
                padding: const EdgeInsets.symmetric(vertical: 8),
                child: Text('加载失败：$_error',
                    style: const TextStyle(fontSize: 12.5, color: Mc.warn)),
              ),

            // ---------- 分仓切换 ----------
            GlassPanel(
              padding: const EdgeInsets.fromLTRB(14, 12, 14, 12),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text('分仓切换',
                      style: TextStyle(fontSize: 15, fontWeight: FontWeight.w600, color: Mc.ink)),
                  const SizedBox(height: 2),
                  const Text('只切换你自己的登录，其他在线用户不受影响，无需重新登录。',
                      style: TextStyle(fontSize: 11.5, color: Mc.inkThird)),
                  const SizedBox(height: 8),
                  for (final w in _warehouses)
                    Padding(
                      padding: const EdgeInsets.symmetric(vertical: 4),
                      child: Row(
                        children: [
                          Expanded(
                            child: Text('${w['name'] ?? ''}（${w['key'] ?? ''}）',
                                style: const TextStyle(fontSize: 13, color: Mc.ink)),
                          ),
                          if (w['is_current'] == true)
                            const Text('当前', style: TextStyle(fontSize: 12, color: Mc.fresh))
                          else
                            OutlinedButton(
                              onPressed: _busy ? null : () => _switchWh(w),
                              child: const Text('切换'),
                            ),
                        ],
                      ),
                    ),
                ],
              ),
            ),
            const SizedBox(height: 12),

            // ---------- 备份 / 恢复 ----------
            GlassPanel(
              padding: const EdgeInsets.fromLTRB(14, 12, 14, 12),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      const Expanded(
                        child: Text('备份与恢复',
                            style: TextStyle(
                                fontSize: 15, fontWeight: FontWeight.w600, color: Mc.ink)),
                      ),
                      OutlinedButton(
                        onPressed: _busy ? null : _createBackup,
                        child: const Text('立即备份'),
                      ),
                    ],
                  ),
                  const SizedBox(height: 2),
                  const Text('恢复会覆盖当前数据，请谨慎；恢复后需要重新登录。',
                      style: TextStyle(fontSize: 11.5, color: Mc.inkThird)),
                  const SizedBox(height: 8),
                  if (_backups.isEmpty)
                    const Text('暂无备份', style: TextStyle(fontSize: 12, color: Mc.inkThird)),
                  for (final b in _backups.take(8))
                    if (b is Map)
                      Padding(
                        padding: const EdgeInsets.symmetric(vertical: 4),
                        child: Row(
                          children: [
                            Expanded(
                              child: Text('${b['name'] ?? ''}',
                                  maxLines: 1,
                                  overflow: TextOverflow.ellipsis,
                                  style: const TextStyle(fontSize: 12.5, color: Mc.ink)),
                            ),
                            TextButton(
                              onPressed: _busy ? null : () => _restore(b.cast<String, dynamic>()),
                              child: const Text('恢复', style: TextStyle(color: Mc.warn)),
                            ),
                          ],
                        ),
                      ),
                ],
              ),
            ),
            const SizedBox(height: 12),

            // ---------- 批量导入 ----------
            GlassPanel(
              padding: const EdgeInsets.fromLTRB(14, 12, 14, 12),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text('批量导入',
                      style: TextStyle(fontSize: 15, fontWeight: FontWeight.w600, color: Mc.ink)),
                  const SizedBox(height: 2),
                  const Text('模板请在电脑端「设置 → 批量导入」下载；这里上传填好的 Excel。',
                      style: TextStyle(fontSize: 11.5, color: Mc.inkThird)),
                  const SizedBox(height: 8),
                  Wrap(
                    spacing: 8,
                    runSpacing: 8,
                    children: [
                      OutlinedButton(
                        onPressed: _busy ? null : () => _importProducts(),
                        child: const Text('导入商品'),
                      ),
                      OutlinedButton(
                        onPressed: _busy ? null : () => _importInbounds(),
                        child: const Text('导入入库单'),
                      ),
                    ],
                  ),
                ],
              ),
            ),
            const SizedBox(height: 12),

            // ---------- 自动出库摘要 ----------
            GlassPanel(
              padding: const EdgeInsets.fromLTRB(14, 12, 14, 12),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    children: [
                      const Expanded(
                        child: Text('自动出库（聚水潭）',
                            style: TextStyle(
                                fontSize: 15, fontWeight: FontWeight.w600, color: Mc.ink)),
                      ),
                      OutlinedButton(
                        onPressed: _busy ? null : _runJst,
                        child: const Text('立即执行'),
                      ),
                    ],
                  ),
                  const SizedBox(height: 4),
                  Text(
                    '当前分仓：${_s(_jst['warehouse_name']).isEmpty ? '—' : _s(_jst['warehouse_name'])}'
                    ' · 定时${wh['enabled'] == true ? '已启用' : '未启用'}',
                    style: const TextStyle(fontSize: 12.5, color: Mc.inkThird),
                  ),
                  Text(
                    '下次执行：${nextRuns.isEmpty ? '未设定时' : nextRuns.join('、')}',
                    style: const TextStyle(fontSize: 12.5, color: Mc.inkThird),
                  ),
                  const SizedBox(height: 2),
                  const Text('账号 / Cookie / 执行分仓等高级项请在电脑端配置。',
                      style: TextStyle(fontSize: 11.5, color: Mc.inkThird)),
                ],
              ),
            ),
          ],
        ),
      ),
    );
  }

  Future<void> _switchWh(Map<String, dynamic> w) async {
    final ok = await _confirm('切换分仓', '仅把你的登录切到「${w['name']}」，其他在线用户不受影响。确认切换？');
    if (ok != true) return;
    setState(() => _busy = true);
    try {
      await ApiService.switchWarehouse(_s(w['key']));
      _toast('已切换到 ${w['name']}');
      await _load();
    } on ApiException catch (e) {
      _toast('切换失败：${e.message}', error: true);
    }
    if (mounted) setState(() => _busy = false);
  }

  Future<void> _createBackup() async {
    setState(() => _busy = true);
    try {
      final r = await ApiService.createBackup();
      _toast('备份完成：${r['name'] ?? ''}');
      await _load();
    } on ApiException catch (e) {
      _toast('备份失败：${e.message}', error: true);
    }
    if (mounted) setState(() => _busy = false);
  }

  Future<void> _restore(Map<String, dynamic> b) async {
    final name = _s(b['name']);
    final ok = await _confirm(
      '恢复备份',
      '确认用「$name」恢复？当前数据会被覆盖，且恢复后需要重新登录。',
      okLabel: '确认恢复',
    );
    if (ok != true) return;
    setState(() => _busy = true);
    try {
      await ApiService.restoreBackup(name);
      _toast('已恢复，请重新登录');
    } on ApiException catch (e) {
      _toast('恢复失败：${e.message}', error: true);
    }
    if (mounted) setState(() => _busy = false);
  }

  Future<void> _importProducts() async {
    final path = await _pickExcel();
    if (path == null) return;
    setState(() => _busy = true);
    try {
      final r = await ApiService.importProducts(path);
      _toast('导入完成：新建 ${r['created'] ?? 0}，更新 ${r['updated'] ?? 0}'
          '${r['failed'] != null ? '，失败 ${r['failed']}' : ''}');
    } on ApiException catch (e) {
      _toast('导入失败：${e.message}', error: true);
    }
    if (mounted) setState(() => _busy = false);
  }

  Future<void> _importInbounds() async {
    final path = await _pickExcel();
    if (path == null) return;
    setState(() => _busy = true);
    Map<String, dynamic> preview;
    try {
      preview = await ApiService.previewImportInbounds(path);
    } on ApiException catch (e) {
      if (mounted) setState(() => _busy = false);
      _toast('解析失败：${e.message}', error: true);
      return;
    }
    if (mounted) setState(() => _busy = false);
    final items = [
      for (final x in ((preview['items'] ?? preview['rows']) as List? ?? const []))
        if (x is Map) x.cast<String, dynamic>(),
    ];
    if (items.isEmpty) {
      _toast('没有解析出可入库的行', error: true);
      return;
    }
    if (!mounted) return;
    final ok = await _confirm('确认导入入库单', '解析出 ${items.length} 行，确认后才会入库。', okLabel: '确认导入');
    if (ok != true) return;
    setState(() => _busy = true);
    try {
      final r = await ApiService.confirmImportInbounds(items);
      _toast('入库完成：${r['created'] ?? items.length} 张单');
    } on ApiException catch (e) {
      _toast('导入失败：${e.message}', error: true);
    }
    if (mounted) setState(() => _busy = false);
  }

  Future<void> _runJst() async {
    final ok = await _confirm('立即执行', '按当前设置在后台执行一次聚水潭导出与导入，确认？', okLabel: '执行');
    if (ok != true) return;
    setState(() => _busy = true);
    try {
      await ApiService.jstRun();
      _toast('已开始执行，稍后刷新查看结果');
      await _load();
    } on ApiException catch (e) {
      _toast('执行失败：${e.message}', error: true);
    }
    if (mounted) setState(() => _busy = false);
  }

  Future<String?> _pickExcel() async {
    final picked = await FilePicker.platform.pickFiles(
      type: FileType.custom,
      allowedExtensions: ['xlsx', 'xls'],
    );
    return picked?.files.single.path;
  }

  Future<bool?> _confirm(String title, String message, {String okLabel = '确定'}) {
    return showDialog<bool>(
      context: context,
      builder: (c) => AlertDialog(
        title: Text(title),
        content: Text(message),
        actions: [
          TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('取消')),
          TextButton(onPressed: () => Navigator.pop(c, true), child: Text(okLabel)),
        ],
      ),
    );
  }
}
