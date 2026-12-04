import 'package:flutter/material.dart';

import '../../providers/auth_provider.dart';
import '../../services/api_service.dart';
import '../desktop_style.dart';
import '../widgets/desktop_motion.dart';
import '../widgets/desktop_ui.dart';
import '../widgets/ws_card.dart';
import 'package:solar_icons/solar_icons.dart';

/// 桌面端「快递费」页：多快递公司（对应 web 的 `default_carrier` + `carriers[]`）。
///
/// GET /api/express/rule 读、PUT 写（实时生效）。出库时按「整单毛重」用
/// 所选公司（商品绑定 → 默认快递）的规则计费：
///   tiered（首重+续重）：fee = first + ceil(max(0, 毛重-1)) × per_extra（不取整时用实际差值）
///   flat（每 kg 单价）：  fee = 毛重 × rate
class DesktopExpressScreen extends StatefulWidget {
  const DesktopExpressScreen({super.key, required this.auth, required this.onNavigate});

  final AuthProvider auth;
  final void Function(String route) onNavigate;

  @override
  State<DesktopExpressScreen> createState() => _DesktopExpressScreenState();
}

/// 数字输入（金额允许小数）
const TextInputType _kNum = TextInputType.numberWithOptions(decimal: true);

/// 整单毛重口径（后端 build_order 写死：商品净重之和 + 每单箱体 0.1kg）
const String _kWeightHint = '整单毛重 = 商品净重之和 + 每单箱体 0.1kg';

/// 预览档位：1 / 2 / 3 / 5 / 10 kg
const List<int> _kPreviewWeights = [1, 2, 3, 5, 10];

double _parse(TextEditingController c) => wsD(double.tryParse(c.text.trim()));

class _DesktopExpressScreenState extends State<DesktopExpressScreen> {
  final TextEditingController _nameCtrl = TextEditingController();
  final TextEditingController _noteCtrl = TextEditingController();
  final TextEditingController _firstCtrl = TextEditingController();
  final TextEditingController _extraCtrl = TextEditingController();
  final TextEditingController _rateCtrl = TextEditingController();

  List<Map<String, dynamic>> _carriers = [];
  String _defaultId = '';
  String _editId = ''; // '' = 正在新增
  String _mode = 'tiered';
  bool _roundUp = true;
  bool _loading = true;
  String? _error;
  String _info = '';

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    _nameCtrl.dispose();
    _noteCtrl.dispose();
    _firstCtrl.dispose();
    _extraCtrl.dispose();
    _rateCtrl.dispose();
    super.dispose();
  }

  /// 整数不带小数点，0 显示空（与网页输入框一致）
  String _numText(double v) {
    if (v == 0) return '';
    return v == v.roundToDouble() ? v.toStringAsFixed(0) : '$v';
  }

  Future<void> _load() async {
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final data = await ApiService.expressRule();
      final list = <Map<String, dynamic>>[];
      final raw = data['carriers'];
      if (raw is List) {
        for (final e in raw) {
          if (e is Map) list.add(Map<String, dynamic>.from(e));
        }
      }
      // 兼容旧版单条规则：转成一家「默认快递」
      if (list.isEmpty) {
        list.add({
          'id': 'default',
          'name': '默认快递',
          'note': '',
          'mode': wsS(data['mode']) == 'flat' ? 'flat' : 'tiered',
          'first_kg_fee': wsD(data['first_kg_fee'], fallback: 3.6),
          'per_extra_kg': wsD(data['per_extra_kg'], fallback: 1),
          'rate_per_kg': wsD(data['rate_per_kg'], fallback: 3.6),
          'round_up': (data['round_up'] as bool?) ?? true,
        });
      }
      final defRaw = wsS(data['default_carrier']);
      final defId = list.any((c) => wsS(c['id']) == defRaw) ? defRaw : wsS(list.first['id']);
      if (!mounted) return;
      setState(() {
        _carriers = list;
        _defaultId = defId;
        _loading = false;
        _info = '已加载 ${list.length} 家快递公司';
      });
      final cur = list.firstWhere((c) => wsS(c['id']) == defId, orElse: () => list.first);
      _select(cur);
    } on ApiException catch (e) {
      if (!mounted) return;
      setState(() {
        _error = '加载规则失败：${e.message}';
        _loading = false;
      });
      wsToast(context, e.message, error: true);
    }
  }

  void _select(Map<String, dynamic> c) {
    setState(() {
      _editId = wsS(c['id']);
      _nameCtrl.text = wsS(c['name']);
      _noteCtrl.text = wsS(c['note']);
      _mode = wsS(c['mode']) == 'flat' ? 'flat' : 'tiered';
      _firstCtrl.text = _numText(wsD(c['first_kg_fee'], fallback: 3.6));
      _extraCtrl.text = _numText(wsD(c['per_extra_kg'], fallback: 1));
      _rateCtrl.text = _numText(wsD(c['rate_per_kg'], fallback: 3.6));
      _roundUp = (c['round_up'] as bool?) ?? true;
    });
  }

  void _startNew() {
    setState(() {
      _editId = '';
      _nameCtrl.clear();
      _noteCtrl.clear();
      _mode = 'tiered';
      _firstCtrl.text = '3.6';
      _extraCtrl.text = '1';
      _rateCtrl.text = '3.6';
      _roundUp = true;
      _info = '正在新增：填好名称与规则后点「保存计费规则」';
    });
  }

  /// 照后端 exprFee 的公式：flat = w × rate；tiered = first + over × per_extra
  double _feeFor(double w) {
    if (_mode == 'flat') {
      return ((w * _parse(_rateCtrl)) * 100).roundToDouble() / 100;
    }
    double over = w - 1;
    if (over < 0) over = 0;
    if (_roundUp && over > 0) over = over.ceilToDouble();
    return ((_parse(_firstCtrl) + over * _parse(_extraCtrl)) * 100).roundToDouble() / 100;
  }

  String _summaryOf(Map<String, dynamic> c) {
    if (wsS(c['mode']) == 'flat') return '每 kg ${wsMoney(wsD(c['rate_per_kg']))}';
    final up = (c['round_up'] as bool?) ?? true;
    return '1kg 内 ${wsMoney(wsD(c['first_kg_fee']))} + 每超 1kg ${wsMoney(wsD(c['per_extra_kg']))}'
        '${up ? '（续重整 kg 向上取整）' : ''}';
  }

  Map<String, dynamic> _draft() => {
        'id': _editId.isEmpty ? 'c${DateTime.now().millisecondsSinceEpoch}' : _editId,
        'name': _nameCtrl.text.trim(),
        'note': _noteCtrl.text.trim(),
        'mode': _mode,
        'first_kg_fee': _parse(_firstCtrl),
        'per_extra_kg': _parse(_extraCtrl),
        'rate_per_kg': _parse(_rateCtrl),
        'round_up': _roundUp,
      };

  Future<void> _save() async {
    final name = _nameCtrl.text.trim();
    if (name.isEmpty) {
      wsToast(context, '请填写快递公司名称', error: true);
      return;
    }
    final raw = _mode == 'tiered' ? [_firstCtrl.text, _extraCtrl.text] : [_rateCtrl.text];
    final bad = raw.any((t) => double.tryParse(t.trim()) == null || double.parse(t.trim()) < 0);
    if (bad) {
      wsToast(context, '请填写正确的费用（≥0）', error: true);
      return;
    }
    final draft = _draft();
    final list = [for (final c in _carriers) Map<String, dynamic>.from(c)];
    final i = list.indexWhere((c) => wsS(c['id']) == wsS(draft['id']));
    if (i >= 0) {
      list[i] = draft;
    } else {
      list.add(draft);
    }
    final defId = _defaultId.isEmpty ? wsS(draft['id']) : _defaultId;
    await _put(list, defId, afterSelect: wsS(draft['id']), okText: '计费规则已保存');
  }

  Future<void> _setDefault(Map<String, dynamic> c) async {
    await _put(_carriers, wsS(c['id']), afterSelect: wsS(c['id']), okText: '已设为默认快递');
  }

  Future<void> _delete(Map<String, dynamic> c) async {
    if (_carriers.length <= 1) {
      wsToast(context, '至少要保留一家快递公司', error: true);
      return;
    }
    final ok = await wsConfirm(
      context,
      title: '删除快递公司',
      message: '确认删除「${wsS(c['name'])}」的计费规则？已出库单的成本不受影响。',
      okLabel: '删除',
      danger: true,
    );
    if (!ok) return;
    final list = [
      for (final x in _carriers)
        if (wsS(x['id']) != wsS(c['id'])) Map<String, dynamic>.from(x),
    ];
    final defId = _defaultId == wsS(c['id']) ? wsS(list.first['id']) : _defaultId;
    await _put(list, defId, afterSelect: defId, okText: '已删除该快递公司');
  }

  Future<void> _put(List<Map<String, dynamic>> list, String defId,
      {String? afterSelect, String okText = '已保存'}) async {
    try {
      final saved = await ApiService.saveExpressRule({'default_carrier': defId, 'carriers': list});
      final out = <Map<String, dynamic>>[];
      final raw = saved['carriers'];
      if (raw is List) {
        for (final e in raw) {
          if (e is Map) out.add(Map<String, dynamic>.from(e));
        }
      }
      if (!mounted) return;
      setState(() {
        if (out.isNotEmpty) _carriers = out;
        final d = wsS(saved['default_carrier']);
        _defaultId = d.isEmpty ? defId : d;
        _info = okText;
      });
      final targetId = afterSelect ?? _defaultId;
      final target = _carriers.where((c) => wsS(c['id']) == targetId).toList();
      if (target.isNotEmpty) _select(target.first);
      wsToast(context, okText);
    } on ApiException catch (e) {
      if (!mounted) return;
      wsToast(context, e.message, error: true);
    }
  }

  @override
  Widget build(BuildContext context) {
    final dark = wsIsDark(context);
    return DesktopPage(
      title: '快递费规则',
      subtitle: '多家快递公司各一套计费规则；出库时按「整单毛重」自动计费，$_kWeightHint。'
          '默认用「默认快递」，也可以在出库关联结算里按单换成其它公司。',
      body: DesktopStateView(
        loading: _loading,
        error: _error,
        onRetry: _load,
        loadingText: '加载计费规则…',
        child: ListView(
          padding: EdgeInsets.zero,
          children: [
            const DesktopRise(
              index: 0,
              child: DesktopNotice(
                '这一份配置会影响出库单的自动快递费行：系统按「整单毛重」算出快递费，'
                '作为一条快递成本写进销售成本，实时生效；已出库单的成本不受影响。',
              ),
            ),
            DesktopRise(
              index: 1,
              child: WsCard(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    WsCardHead(
                      title: '快递公司（${_carriers.length}）',
                      icon: SolarIconsOutline.scooter,
                      trailing: DesktopButton(
                        label: '新增',
                        icon: SolarIconsOutline.addCircle,
                        small: true,
                        onPressed: _startNew,
                      ),
                    ),
                    if (_carriers.isEmpty)
                      Padding(
                        padding: const EdgeInsets.symmetric(vertical: 12),
                        child: Text('暂无快递规则，点「新增」添加（如 京东快递 / 中通 / 顺丰）',
                            style: TextStyle(
                                fontSize: 12.5,
                                color: dark ? WsTokens.mutedDark : WsTokens.mutedLight)),
                      )
                    else
                      DesktopGrid(
                        dense: true,
                        cols: const [
                          DesktopCol('快递公司', width: 220),
                          DesktopCol('计费规则', width: 380),
                          DesktopCol('备注', width: 180),
                          DesktopCol('操作', width: 320),
                        ],
                        rows: [
                          for (final c in _carriers)
                            DesktopRow(
                              cells: [
                                wsCell(
                                  '${wsS(c['name'])}${wsS(c['id']) == _defaultId ? '（默认）' : ''}',
                                  bold: wsS(c['id']) == _defaultId || wsS(c['id']) == _editId,
                                ),
                                wsCell(_summaryOf(c)),
                                wsCell(wsS(c['note']).isEmpty ? '—' : wsS(c['note'])),
                                Row(
                                  mainAxisSize: MainAxisSize.min,
                                  children: [
                                    DesktopButton(
                                      label: '编辑',
                                      small: true,
                                      onPressed: () => _select(c),
                                    ),
                                    const SizedBox(width: 6),
                                    if (wsS(c['id']) != _defaultId)
                                      DesktopButton(
                                        label: '设为默认',
                                        small: true,
                                        onPressed: () => _setDefault(c),
                                      ),
                                    const SizedBox(width: 6),
                                    DesktopButton(
                                      label: '删除',
                                      small: true,
                                      kind: DesktopButtonKind.danger,
                                      onPressed: () => _delete(c),
                                    ),
                                  ],
                                ),
                              ],
                            ),
                        ],
                      ),
                  ],
                ),
              ),
            ),
            DesktopRise(
              index: 2,
              child: WsCard(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    WsCardHead(
                      title: _editId.isEmpty ? '新增快递公司 / 计费规则' : '编辑计费规则',
                      icon: SolarIconsOutline.documentAdd,
                      trailing: Text(
                        _editId.isEmpty ? '新公司' : '正在编辑',
                        style: const TextStyle(fontSize: 12, color: WsTokens.mutedLight),
                      ),
                    ),
                    Wrap(
                      spacing: 20,
                      runSpacing: 16,
                      crossAxisAlignment: WrapCrossAlignment.center,
                      children: [
                        DesktopLabeled(
                          label: '名称',
                          child: DesktopTextField(
                            controller: _nameCtrl,
                            width: 200,
                            hintText: '如 京东快递 / 中通',
                            onChanged: (_) => setState(() {}),
                          ),
                        ),
                        DesktopLabeled(
                          label: '备注',
                          child: DesktopTextField(
                            controller: _noteCtrl,
                            width: 220,
                            hintText: '选填',
                            onChanged: (_) => setState(() {}),
                          ),
                        ),
                        DesktopLabeled(
                          label: '计费模式',
                          child: DesktopSelect<String>(
                            width: 240,
                            value: _mode,
                            options: const [
                              DesktopOption('tiered', '首重 + 续重（1kg 内多少钱，每超 1kg 加收）'),
                              DesktopOption('flat', '每 kg 单价'),
                            ],
                            onChanged: (v) => setState(() => _mode = v ?? 'tiered'),
                          ),
                        ),
                        if (_mode == 'tiered') ...[
                          DesktopLabeled(
                            label: '1kg 以内（元）',
                            child: DesktopTextField(
                              controller: _firstCtrl,
                              width: 140,
                              hintText: '首重，如 3.6',
                              keyboardType: _kNum,
                              inputFormatters: DesktopTextField.decimalOnly,
                              onChanged: (_) => setState(() {}),
                            ),
                          ),
                          DesktopLabeled(
                            label: '每超 1kg 加收（元）',
                            child: DesktopTextField(
                              controller: _extraCtrl,
                              width: 140,
                              hintText: '续重，如 1',
                              keyboardType: _kNum,
                              inputFormatters: DesktopTextField.decimalOnly,
                              onChanged: (_) => setState(() {}),
                            ),
                          ),
                          _roundUpToggle(),
                        ] else
                          DesktopLabeled(
                            label: '每 1kg 单价（元）',
                            child: DesktopTextField(
                              controller: _rateCtrl,
                              width: 140,
                              hintText: '每 kg 单价',
                              keyboardType: _kNum,
                              inputFormatters: DesktopTextField.decimalOnly,
                              onChanged: (_) => setState(() {}),
                            ),
                          ),
                      ],
                    ),
                    const SizedBox(height: 18),
                    Row(
                      children: [
                        DesktopButton(
                          label: '保存计费规则',
                          icon: SolarIconsOutline.diskette,
                          kind: DesktopButtonKind.success,
                          onPressed: _save,
                        ),
                        const SizedBox(width: 10),
                        DesktopButton(label: '刷新', icon: SolarIconsOutline.refresh, onPressed: _load),
                        if (_info.isNotEmpty) ...[
                          const SizedBox(width: 14),
                          Text(_info,
                              style: const TextStyle(fontSize: 12.5, color: WsTokens.mutedLight)),
                        ],
                      ],
                    ),
                    const SizedBox(height: 10),
                    Align(
                      alignment: Alignment.centerLeft,
                      child: Text(
                        '口径：$_kWeightHint（重量单位：kg）',
                        style: TextStyle(
                          fontSize: 12,
                          color: dark ? WsTokens.mutedDark : WsTokens.mutedLight,
                        ),
                      ),
                    ),
                  ],
                ),
              ),
            ),
            DesktopRise(
              index: 3,
              child: WsCard(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    WsCardHead(
                      title: '计费预览（毛重 = 净重 + 0.1kg 箱重）',
                      icon: SolarIconsOutline.eye,
                      trailing: Text(
                        '${_nameCtrl.text.trim().isEmpty ? '未命名' : _nameCtrl.text.trim()}：'
                        '${_mode == 'flat' ? '每 kg 单价' : (_roundUp ? '首重+续重（续重整 kg 向上取整）' : '首重+续重（续重按实际差值）')}',
                        style: const TextStyle(fontSize: 12, color: WsTokens.mutedLight),
                      ),
                    ),
                    DesktopGrid(
                      dense: true,
                      cols: const [
                        DesktopCol('毛重', width: 160),
                        DesktopCol('快递费', width: 160, right: true),
                      ],
                      rows: [
                        for (final w in _kPreviewWeights)
                          DesktopRow(
                            cells: [
                              wsCell('毛重 ${w}kg'),
                              wsCell(wsMoney(_feeFor(w.toDouble())), bold: true),
                            ],
                          ),
                      ],
                    ),
                  ],
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _roundUpToggle() {
    return InkWell(
      borderRadius: BorderRadius.circular(WsTokens.radius),
      onTap: () => setState(() => _roundUp = !_roundUp),
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 4, vertical: 4),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            Checkbox(
              value: _roundUp,
              visualDensity: VisualDensity.compact,
              materialTapTargetSize: MaterialTapTargetSize.shrinkWrap,
              onChanged: (v) => setState(() => _roundUp = v ?? true),
            ),
            const Text('续重按整 kg 向上取整', style: TextStyle(fontSize: 12.5)),
            const SizedBox(width: 6),
            const Text('（如 1.5kg 按 2kg 计费）',
                style: TextStyle(fontSize: 11.5, color: WsTokens.mutedLight)),
          ],
        ),
      ),
    );
  }
}
