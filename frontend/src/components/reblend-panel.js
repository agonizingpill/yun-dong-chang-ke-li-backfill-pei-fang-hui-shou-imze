import {el} from '../dom.js';
import {mill} from '../mill-api.js';
import {desk} from '../mill-state.js';
import {actionForm, input, mayWrite, select} from '../weights.js';
import {status} from '../widgets.js';
import {layers} from './layers.js';

const BIN_KEYS = ['fine_g', 'medium_g', 'coarse_g'];
const BIN_LABELS = ['细粒（g）', '中粒（g）', '粗粒（g）'];

function pct(parts) {
  return parts.map(value => +(value * 100).toFixed(2));
}

function errorLine(title, value, good) {
  return el('p', {class: 'mono ' + (good ? 'ok-text' : 'warn-text')},
    title + ' CLR 误差 ' + Number(value).toFixed(4));
}

export async function reblendPanel(role, knownZones) {
  let zones = knownZones;
  if (!zones) {
    try {
      ({zones} = await mill.bay());
    } catch (error) {
      return el('section', {class: 'ledger reblend-panel'},
        el('h2', {}, '新料试拌拟合 · 三档占比校准'), status(error.message, 'error'));
    }
  }
  const zonePicker = select('reblend_zone', '拟合场区',
    zones.map(zone => [zone.code, zone.label]));
  const picker = zonePicker.querySelector('select');
  picker.value = desk.selectedZone || 'YH-NORTH';

  const trialHost = el('div', {class: 'folds'});
  const activeHost = el('div', {});
  const resultHost = el('div', {});
  const enableHost = el('div', {});
  const receiptHost = el('div', {});
  let evaluation = null;
  let lastActivation = null;

  function zoneCode() {
    return picker.value;
  }

  async function loadTrials() {
    const data = await mill.trials(zoneCode());
    const rows = data.trials || [];
    activeHost.replaceChildren();
    if (data.active_calibration) {
      const cal = data.active_calibration;
      activeHost.append(el('div', {class: 'result-sheet flash'},
        el('h3', {}, '当前启用配比 ' + cal.code),
        layers([cal.fine_pt, cal.medium_pt, cal.coarse_pt], '%'),
        el('p', {class: 'mono'}, '盲验拟合误差 ' + Number(cal.fit_error).toFixed(4) +
          ' · 标称误差 ' + Number(cal.nominal_error).toFixed(4)),
        status('启用后旧预览失效：请回到上方重新计算配方，再锁料。已锁称量单照原方称。')));
    }
    if (!rows.length) {
      trialHost.replaceChildren(status('该场区还没有试拌筛单。关联一张已发料称量单补录三档筛余。'));
      return;
    }
    trialHost.replaceChildren(...rows.map(row => el('details', {class: 'trial-row'},
      el('summary', {}, row.code + ' · 发料单 ' + row.ticket_code + ' · 第 ' + row.revision + ' 版'),
      layers([row.fine_g, row.medium_g, row.coarse_g]),
      el('p', {}, '细 ' + row.fine_g + ' / 中 ' + row.medium_g + ' / 粗 ' + row.coarse_g +
        (row.foreign_g ? ' / 杂 ' + row.foreign_g : '')))));
  }

  async function refresh() {
    try {
      await loadTrials();
    } catch (error) {
      trialHost.replaceChildren(status(error.message, 'error'));
    }
  }

  picker.addEventListener('change', () => {
    desk.selectedZone = picker.value;
    evaluation = null;
    resultHost.replaceChildren();
    enableHost.replaceChildren();
    receiptHost.replaceChildren();
    refresh();
  });

  const children = [
    el('h2', {}, '新料试拌拟合 · 三档占比校准'),
    el('p', {class: 'intro'}, '标称粒径与试拌对不上时，按场区收集试拌筛单：用发料单实秤和锁料时的原筛分版反演质量构成。凑齐三单才拟合，最近发料的一单整单留作盲验；混料 CLR 误差小于标称占比时才启用。'),
    zonePicker,
    activeHost,
    el('div', {class: 'workspace-split sieve'},
      el('section', {class: 'action'}, el('h3', {}, '试拌筛单（按场区）'), trialForm(), trialHost),
      el('section', {class: 'ledger'}, el('h3', {}, '拟合与盲验'), fitForm(), resultHost, enableHost, receiptHost)),
  ];

  function trialForm() {
    if (!mayWrite(role)) return status('只读角色可查看试拌筛单与启用版本。');
    return actionForm('trial-entry', [
      input('ticket_code', '关联发料单编号', {placeholder: 'WT-1124-A', required: ''}),
      el('div', {class: 'fields'}, BIN_KEYS.map((key, i) =>
        input(key, BIN_LABELS[i], {type: 'number', min: '0', max: '1000', step: '1'}))),
    ], '补录试拌筛单', async values => {
      await mill.addTrial({
        zone_code: zoneCode(),
        ticket_code: values.get('ticket_code'),
        fine_g: Number(values.get('fine_g')),
        medium_g: Number(values.get('medium_g')),
        coarse_g: Number(values.get('coarse_g')),
      });
      await refresh();
      return '试拌筛单已补录';
    });
  }

  function fitForm() {
    if (!mayWrite(role)) return status('作业员或复核员可拟合并启用。');
    return actionForm('reblend-fit', [], '凑齐三单 · 拟合新料三档并盲验', async () => {
      resultHost.replaceChildren(status('拟合计算中…'));
      const report = await mill.reblend({zone_code: zoneCode()});
      evaluation = report;
      renderEvaluation();
      return '拟合完成：盲验单 ' + report.blind_ticket_code;
    });
  }

  function renderEvaluation() {
    const report = evaluation;
    if (!report) return;
    const fittedPct = pct(report.fitted_parts);
    const nominalPct = pct(report.nominal_parts);
    resultHost.replaceChildren(el('div', {class: 'result-sheet flash'},
      el('h3', {}, '拟合结果 · 盲验单 ' + report.blind_ticket_code),
      el('p', {}, '拟合新料三档（细/中/粗 %）'),
      layers(fittedPct, '%'),
      el('p', {}, '场区标称三档'),
      layers(nominalPct, '%'),
      errorLine('拟合占比', report.fit_error, report.should_enable),
      errorLine('标称占比', report.nominal_error, false),
      el('p', {class: report.should_enable ? 'status ok' : 'status error', role: 'status'},
        report.should_enable
          ? '拟合 CLR 误差更小，可以启用。启用后旧预览失效，需重新计算才可锁料。'
          : '拟合盲验误差未小于标称占比，不能启用。')));
    enableHost.replaceChildren();
    receiptHost.replaceChildren();
    if (report.should_enable && mayWrite(role)) {
      enableHost.append(enableSimpleForm(report), enableCombinedForm(report));
    }
  }

  function rememberReceipt(receipt) {
    lastActivation = receipt.payload;
    const replay = status('');
    async function retry() {
      replay.className = 'status';
      replay.textContent = '按原回执提交中…';
      try {
        const again = await mill.activateReblend(lastActivation);
        replay.className = 'status ok';
        replay.textContent = again.replayed
          ? '回执丢失重试：返回原回执 ' + again.code + '，未重复发布。'
          : '已发布回执 ' + again.code;
        await refresh();
      } catch (error) {
        replay.className = 'status error';
        replay.textContent = error.message;
      }
    }
    receiptHost.replaceChildren(el('div', {class: 'result-sheet flash'},
      el('h3', {}, '启用回执 ' + receipt.code),
      layers(receipt.points || pct(receipt.fitted_parts), '%'),
      el('p', {class: 'mono'}, '状态 ' + receipt.state + ' · 样本版本 ' + (receipt.sample_rev ?? '')),
      el('button', {type: 'button', class: 'quiet', onclick: retry}, '回执丢失？用原编号重试（不重复发布）'),
      replay));
  }

  function enableSimpleForm(report) {
    return actionForm('reblend-enable', [
      input('code', '启用回执编号', {placeholder: 'RC-1124-1', required: ''}),
    ], '启用拟合配比', async values => {
      const payload = {code: values.get('code'), token: report.token};
      const receipt = await mill.activateReblend(payload);
      rememberReceipt({...receipt, payload});
      await refresh();
      return receipt.code + ' 已启用；旧预览失效，请重算后锁料';
    });
  }

  function enableCombinedForm(report) {
    return el('div', {class: 'combined-enable'},
      el('h4', {}, '补录筛单与启用同时提交'),
      actionForm('reblend-enable-with-trial', [
        input('code', '启用回执编号', {placeholder: 'RC-1124-2', required: ''}),
        input('ticket_code', '同时补录的发料单号', {placeholder: 'WT-1124-C', required: ''}),
        el('div', {class: 'fields'}, BIN_KEYS.map((key, i) =>
          input('trial_' + key, BIN_LABELS[i], {type: 'number', min: '0', max: '1000', step: '1', required: ''}))),
      ], '补录筛单并启用（同一事务）', async values => {
        const payload = {
          code: values.get('code'),
          token: report.token,
          trial: {
            ticket_code: values.get('ticket_code'),
            fine_g: Number(values.get('trial_fine_g')),
            medium_g: Number(values.get('trial_medium_g')),
            coarse_g: Number(values.get('trial_coarse_g')),
          },
        };
        const receipt = await mill.activateReblend(payload);
        rememberReceipt({...receipt, payload});
        await refresh();
        return receipt.code + '：补录与启用已同时落账';
      }));
  }

  const panel = el('section', {class: 'ledger reblend-panel'}, ...children);
  refresh().catch(error => trialHost.replaceChildren(status(error.message, 'error')));
  return panel;
}
