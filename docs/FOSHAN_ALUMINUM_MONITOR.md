# 大沥铝材网：南海灵通（含票）持续监测

## 已确认的用户口径

2026-12-01用户要求持续关注 www.lvdingjia.com 的铝价，并明确选择“南海灵通（含票）”。看板独立项为 `foshan_aluminum`，显示“佛山铝价·南海灵通（含票）”；单位元/吨，以网站均价为主，同时保存区间、报价涨跌和实际交易日。不能混入南海无票、长江、南储或旧的生意社铝价。

公开中文主页：https://www.lvdingjia.com/ 。产品链接锁定 `/price/nanhai1/`，同一报价日期链接为 `/price/nanhai1/YYYYMMDD.htm`。官方国际站历史同品种ID为 `01ecbbfc-bf00-cb69-2a45-6a0b75b0d9dc`；无票ID `01ecbbfc-d200-73fe-debc-7625bd106880` 必须排除。

## 每次监测操作

1. 先读AGENTS.md及本文件。使用web工具实际打开该站公开页面核验南海灵通含票均价、低高、真实日期与涨跌方向；优先中文主页，必要时使用已确认同品种的官方国际站历史页面。不能将搜索摘要、旧缓存或用户截图当成今日价。受限内容、登录、付费或验证码不绕过。
2. 本机普通HTTP目前可能TLS断连，故采集器采用“正常HTTP尽力读取 + 经网页核验的受控公开CSV”。若直连失败，不声称直连刷新成功。网页也读不到时保留真实旧日期并记录失败，不填0、改日期或拿其他铝价补位。
3. 网站表格文本可能只显示涨跌绝对值（如40）；必须核实方向。可以用同品种相邻有效交易日均价差，并核对绝对幅度；方向未知则不传change，绝不能猜成上涨。固定票据口径“含票”，不自行换算税率。
4. 对实际核验值运行 `.venv/Scripts/python.exe scripts/foshan_aluminum.py --record --date YYYY-MM-DD --price 均价 --low 最低 --high 最高 --change 带正负号涨跌元每吨 --source-url 已核验官方HTTPS网页 --observed-at 带时区ISO时间`。未核实涨跌时省略 `--change`。脚本校验日期、品种URL、正价、区间和中点，按真实日期更新 `data/public_references/foshan_aluminum.csv`，保留其他历史、备份及审计。
5. 再执行原有 `run_daily.ps1 -BackfillDays 180`（手动统一发布时可加 `-SkipPostRefreshHealthCheck`），核对 `data/latest.json` 中该项及实际日期。`summary.reference_warnings`是参考源连接/核验说明，不得当作已获新价，也不得为消除警告删历史或强制改日。
6. 需要同步网站公开参考时运行 `.venv/Scripts/python.exe scripts/publish_foshan_reference.py --publish`。该脚本只从远端main建立自己的隔离工作树，合并并保留远端和本地全部已核验公开参考日期，只提交 `data/public_references/foshan_aluminum.csv`；同价例行核验不重复触发发布。不得从主工作区git add全部、强制重置、推送其他业务文件或内部资料。
7. 脚本若有公开记录变化，会推送main并触发现有daily-pages.yml。继续核对其build/deploy成功，再回读公网data.js的 `foshan_aluminum` 均价、区间、含票口径和真实交易日。无变化时按原兜底规则检查现有运行，不额外重复触发。所有旧原料防回退检查必须保留。

## 数据与计算边界

- 该公开基准独立保存，既有 `aluminum` 及电池铝箔、泵体铝件代理来源和历史不替换。
- 基准 `impact_weight=0`、`reference_only=true`，不重复计入综合成本指数或类内模型平均；仍可看趋势、历史和导出Excel。
- 首次未取得有效价时允许原36项继续发布并提示；一旦该ID发布过，后续缺失或日期倒退仍硬拒绝，不能借“可选”绕过保护。
- CSV只包含该网站的公开行情，供应商报价、采购合同、BOM、库存等内部数据不得写入或上传。只发布CSV，不发布backups和audit日志。

## 初始核验与当前状态

2026-12-01从官方同品种历史页面核实并录入22条公开记录（2026-11-02至2026-12-01），最新均价23230元/吨，区间23180—23280元/吨，较上一报价下调40元/吨。最旧记录涨跌方向无法由当前窗口验证，保留空值。历史没有用现有铝价拼接。

本文件定义持续监测流程；实际发布状态须核对工作流和线上 data.js，不能以本文时间代替报价日期。
