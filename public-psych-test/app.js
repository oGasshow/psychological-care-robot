import {calculate, category, question, scales} from './scales.js';

const app = document.getElementById('app');
let scale;
let index;
let answers;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(text, action, className = 'button') {
  const node = element('button', text, className);
  node.type = 'button';
  node.addEventListener('click', action);
  return node;
}

function show(content, focus) {
  app.replaceChildren(content);
  if (focus) {
    focus.tabIndex = -1;
    focus.focus({preventScroll: true});
    window.scrollTo(0, 0);
  }
}

function home(focus = true) {
  scale = undefined;
  answers = [];
  const content = element('div');
  const intro = element('section', '', 'intro');
  const title = element('h1', '了解最近的自己');
  intro.append(title, element('p', '从睡眠、压力或情绪中选一个你想了解的方向。按真实感受作答，结果仅供自我参考。'));
  const cards = element('div', '', 'scale-grid');
  for (const tool of scales) {
    const card = button('', () => start(tool), 'scale-card');
    card.append(
      element('span', tool.id, 'scale-id'),
      element('span', tool.name, 'scale-name'),
      element('span', tool.topic + ' · ' + tool.items.length + ' 题', 'scale-meta'),
      element('span', '开始自评', 'scale-action'),
    );
    cards.append(card);
  }
  content.append(intro, cards, element('p', '量表采用中文参考表述。需要临床或研究评估时，请使用相应的正式版本。', 'fine-print'));
  show(content, focus ? title : null);
}

function start(tool) {
  scale = tool;
  index = 0;
  answers = Array(scale.items.length).fill(null);
  renderQuestion();
}

function renderQuestion() {
  const current = question(scale, index);
  const panel = element('section', '', 'panel');
  const title = element('h1', scale.id + ' · ' + scale.name);
  const progressLabel = element('p', '', 'progress-label');
  const progress = element('progress');
  progress.max = answers.length;
  progress.setAttribute('aria-label', '作答进度');
  progressLabel.setAttribute('aria-live', 'polite');
  function updateProgress() {
    progress.value = answers.filter(answer => answer !== null).length;
    progressLabel.textContent = '第 ' + (index + 1) + ' / ' + answers.length + ' 题 · 已答 ' + progress.value + ' 题';
  }
  panel.append(button('返回量表选择', leave, 'text-button'), title, progressLabel, progress, element('p', scale.prompt, 'prompt'));
  const choices = element('fieldset', '', 'choices');
  const legend = element('legend', current.text);
  choices.append(legend);

  const last = index === answers.length - 1;
  const next = button(last ? '查看结果' : '下一题', () => {
    if (answers[index] === null) return;
    if (last) {
      renderResult();
    } else {
      index += 1;
      renderQuestion();
    }
  });
  next.disabled = answers[index] === null;
  current.options.forEach((option, position) => {
    const value = position + (scale.min ?? 0);
    const label = element('label', '', 'choice');
    const radio = element('input');
    radio.type = 'radio';
    radio.name = 'answer';
    radio.checked = answers[index] === value;
    radio.addEventListener('change', () => {
      answers[index] = value;
      next.disabled = false;
      updateProgress();
    });
    label.append(radio, element('span', option));
    choices.append(label);
  });
  const actions = element('div', '', 'actions');
  const previous = button('上一题', () => {
    index -= 1;
    renderQuestion();
  }, 'button secondary');
  previous.disabled = index === 0;
  actions.append(previous, next);
  panel.append(choices, actions);
  updateProgress();
  show(panel, legend);
}

function leave() {
  if (answers.some(answer => answer !== null) && !window.confirm('返回后，本次作答会被清除。是否返回？')) return;
  home();
}

function scoreCard(name, score, maximum, bands) {
  const card = element('section', '', 'score-card');
  const number = element('p', '', 'score-number');
  number.append(element('strong', String(score)), element('span', ' / ' + maximum + ' 分'));
  card.append(element('h2', name), number);
  if (!bands) return card;

  const band = category(score, bands);
  card.append(element('p', band[2], 'current-category'));
  const list = element('ul', '', 'ranges');
  for (const range of bands) {
    const row = element('li', '', range === band ? 'active' : '');
    if (range === band) row.setAttribute('aria-current', 'true');
    row.append(element('span', range[0] + '–' + range[1] + ' 分'), element('span', range[2]));
    list.append(row);
  }
  card.append(list);
  return card;
}

function renderResult() {
  const result = calculate(scale, answers);
  const panel = element('section', '', 'panel result');
  const title = element('h1', scale.id + ' 自评结果');
  panel.append(title);

  if (result.showSupport) {
    const support = element('aside', '', 'support');
    support.append(
      element('h2', '此刻的感受值得被认真对待'),
      element('p', '你提到过不想活下去或伤害自己的念头。请尽快让信任的人知道，也可以联系专业心理或医疗人员。如果你担心自己此刻可能受伤，请立即联系当地紧急服务，或请身边的人陪你前往急诊。'),
    );
    panel.append(support);
  }
  panel.append(scoreCard('总分', result.score, scale.max, scale.bands));
  if (result.dimensions) {
    panel.append(element('p', '总分是三个维度换算分之和。分级请分别看各维度，总分不作分级。', 'fine-print'));
    const dimensions = element('div', '', 'dimensions');
    for (const dimension of result.dimensions) {
      dimensions.append(scoreCard(dimension.name, dimension.score, 42, dimension.bands));
    }
    panel.append(dimensions);
  }
  if (scale.note) panel.append(element('p', scale.note, 'fine-print'));
  const source = element('a', scale.source[0]);
  source.href = scale.source[1];
  source.target = '_blank';
  source.rel = 'noopener noreferrer';
  const credits = element('p', '量表来源：', 'fine-print');
  credits.append(source);
  panel.append(element('p', '仅供自我参考，不构成医学诊断。', 'fine-print'), credits);
  const actions = element('div', '', 'actions');
  actions.append(button('重新测试', () => start(scale), 'button secondary'), button('返回选择其他量表', () => home()));
  panel.append(actions);
  show(panel, title);
}

home(false);
