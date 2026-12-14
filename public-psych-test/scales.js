const frequency = ['完全没有', '有几天', '超过一半的天数', '几乎每天'];
const severity = ['没有', '轻微', '中等', '严重', '非常严重'];
const sleepBands = [
  [0, 7, '无明显失眠'], [8, 14, '轻度（亚临床）失眠'],
  [15, 21, '中度临床失眠'], [22, 28, '重度临床失眠'],
];
const levels = ['正常参考', '轻度', '中度', '重度', '极重度'];
const dassDimensions = [
  {name: '抑郁', items: [3, 5, 10, 13, 16, 17, 21], bands: dassBands([9, 13, 20, 27, 42])},
  {name: '焦虑', items: [2, 4, 7, 9, 15, 19, 20], bands: dassBands([7, 9, 14, 19, 42])},
  {name: '压力', items: [1, 6, 8, 11, 12, 14, 18], bands: dassBands([14, 18, 25, 33, 42])},
];

function dassBands(upperLimits) {
  return upperLimits.map((limit, index) => [index ? upperLimits[index - 1] + 1 : 0, limit, levels[index]]);
}

export const scales = [
  {
    id: 'PHQ-9', name: '患者健康问卷', topic: '低落与兴趣', period: '最近两周',
    prompt: '过去两周，下列情况有多频繁地困扰你？',
    source: ['PHQ Screeners', 'https://www.phqscreeners.com/'],
    options: frequency, max: 27,
    items: [
      '做事情时缺少兴趣或乐趣。', '觉得情绪低落、沮丧或没有希望。',
      '难以入睡、睡不安稳，或睡得过多。', '觉得疲倦或缺乏精力。',
      '胃口不好，或吃得过多。', '觉得自己很糟、像是失败了，或让自己或家人失望。',
      '难以集中注意力，比如看报或看电视时。',
      '动作或说话慢到别人能察觉，或相反，坐立不安、比平时动得多。',
      '有过觉得自己不如死去，或想用某种方式伤害自己的念头。',
    ],
    bands: [
      [0, 4, '正常参考'], [5, 9, '轻度抑郁倾向'], [10, 14, '中度抑郁倾向'],
      [15, 19, '中重度抑郁倾向'], [20, 27, '重度抑郁倾向'],
    ],
  },
  {
    id: 'GAD-7', name: '广泛性焦虑量表', topic: '紧张与担忧', period: '最近两周',
    prompt: '过去两周，下列情况有多频繁地困扰你？',
    source: ['PHQ Screeners', 'https://www.phqscreeners.com/'],
    options: frequency, max: 21,
    items: [
      '感到紧张、焦虑或坐立不宁。', '无法停止或控制担忧。',
      '对各种不同的事情担心得太多。', '难以放松。',
      '烦躁不安，以至于难以安坐。', '容易心烦或急躁。',
      '感到害怕，好像有什么可怕的事情要发生。',
    ],
    bands: [[0, 4, '正常参考'], [5, 9, '轻度焦虑倾向'], [10, 14, '中度焦虑倾向'], [15, 21, '重度焦虑倾向']],
  },
  {
    id: 'DASS-21', name: '抑郁、焦虑与压力量表简版', topic: '三维度情绪', period: '最近一周',
    prompt: '回想过去一周，选择下列描述符合你的程度或出现的时间。',
    source: ['新南威尔士大学 DASS', 'https://www2.psy.unsw.edu.au/dass/'],
    options: ['完全不符合', '有时或有点符合', '经常或相当符合', '大部分时间或非常符合'],
    max: 126, multiplier: 2, dimensions: dassDimensions,
    items: [
      '我觉得很难让自己平静下来。', '我察觉到嘴巴发干。', '我几乎感受不到积极的情绪。',
      '没有运动时，我也会呼吸急促或觉得气不够用。', '我觉得很难主动开始做事。',
      '我常对事情反应过度。', '我出现过发抖的情况，比如手抖。', '我觉得自己消耗了很多紧张的精力。',
      '我担心在某些场合突然惊慌，让自己难堪。', '我觉得没有什么值得期待。',
      '我发现自己容易烦躁。', '我觉得很难放松。', '我觉得情绪低落、郁郁寡欢。',
      '做事被耽搁时，我很难忍受。', '我感觉自己快要惊慌失控。',
      '我很难对任何事提起热情。', '我觉得自己没有什么价值。', '我发觉自己容易被惹恼。',
      '没有体力活动时，我也会察觉到心跳加快或不规律。',
      '没有明显原因，我也会害怕。', '我觉得生活没有意义。',
    ],
  },
  {
    id: 'PSS-10', name: '感知压力量表', topic: '生活压力', period: '最近一个月',
    prompt: '回想过去一个月，下面的感受或想法出现过多频繁？',
    source: ['卡内基梅隆大学感知压力量表资料', 'https://www.cmu.edu/dietrich/psychology/stress-immunity-disease-lab/scales/index.html'],
    options: ['从不', '几乎从不', '有时', '相当经常', '非常经常'],
    max: 40, reverse: [4, 5, 7, 8],
    items: [
      '你有多常因为发生了意料之外的事情而心烦？',
      '你有多常觉得无法掌控生活中重要的事情？',
      '你有多常感到紧张、有压力？',
      '你有多常对处理自己的问题有信心？',
      '你有多常觉得事情进展顺利、符合自己的心意？',
      '你有多常觉得事情太多，无法一一应付？',
      '你有多常能控制生活中的烦恼？',
      '你有多常觉得自己能掌握局面？',
      '你有多常因为无法控制的事情而生气？',
      '你有多常觉得困难堆得太多，已经难以克服？',
    ],
    bands: [[0, 13, '低压力水平'], [14, 26, '中等压力水平'], [27, 40, '高压力水平']],
    note: '这里的分段用于帮助理解分数。感知压力量表没有通用的临床诊断切点。',
  },
  {
    id: 'ISI', name: '失眠严重程度指数量表', topic: '睡眠困扰', period: '最近两周',
    prompt: '根据过去两周的实际睡眠情况作答。每题的选项可能不同。',
    source: ['ISI 量表及版本说明（Mapi Research Trust）', 'https://eprovide.mapi-trust.org/instruments/insomnia-severity-index'],
    options: severity, max: 28,
    items: [
      '你入睡困难的程度如何？', '你夜里醒来后难以继续睡的程度如何？',
      '你早上醒得比预期早的程度如何？',
      {text: '你对目前的睡眠状况有多满意？', options: ['非常满意', '满意', '一般', '不满意', '非常不满意']},
      {text: '你觉得别人能在多大程度上察觉睡眠问题降低了你的生活质量？', options: ['完全察觉不到', '稍微能察觉', '中等程度', '明显能察觉', '非常明显']},
      {text: '目前的睡眠问题让你有多担心或苦恼？', options: ['完全不担心', '有点担心', '中等程度', '很担心', '非常担心']},
      {text: '睡眠问题在多大程度上影响了你的日常生活，例如工作、家务、注意力或情绪？', options: ['完全没有影响', '稍有影响', '中等影响', '影响很大', '影响非常大']},
    ],
    bands: sleepBands,
  },
  {
    id: 'WHO-5', name: '世界卫生组织五项身心健康指标', topic: '身心愉悦感', period: '最近两周',
    prompt: '过去两周，你有多少时间有下列感受？',
    source: ['世界卫生组织 WHO-5', 'https://www.who.int/publications/m/item/WHO-UCN-MSD-MHE-2024.01'],
    options: ['完全没有', '有时', '少于一半的时间', '多于一半的时间', '大部分时间', '所有时间'],
    max: 100, multiplier: 4,
    items: [
      '我感觉心情愉快、精神不错。', '我感觉平静而放松。', '我感觉有活力、干劲充足。',
      '我醒来时觉得精神清爽、休息充分。', '我的日常生活里有让我感兴趣的事情。',
    ],
    bands: [
      [0, 28, '提示可能存在抑郁风险，建议进一步专业评估'],
      [29, 50, '身心愉悦感偏低，需关注休息与调节'], [51, 100, '身心状态整体良好'],
    ],
    note: '分数越高，表示过去两周自评的身心状态越好。',
  },
  {
    id: 'K10', name: '凯斯勒心理困扰量表', topic: '整体心理困扰', period: '最近四周',
    prompt: '回想过去四周，下面这些感受出现了多少时间？',
    source: ['哈佛医学院 National Comorbidity Survey', 'https://www.hcp.med.harvard.edu/ncs/k6_scales.php'],
    options: ['从未', '少部分时间', '有些时候', '大部分时间', '所有时间'],
    min: 1, max: 50,
    items: [
      '没有明显原因却感到疲惫。', '感到紧张。', '紧张得很难平静下来。',
      '觉得没有希望。', '心神不宁或坐立不安。', '坐立不安到无法坐定。',
      '感到情绪低落。', '觉得每件事做起来都很费力。', '难过得什么也无法让自己振作。',
      '觉得自己没有价值。',
    ],
    bands: [[10, 19, '心理状态良好，低困扰风险'], [20, 24, '轻度心理困扰'], [25, 29, '中度心理困扰'], [30, 50, '重度心理困扰']],
  },
];

export function question(scale, index) {
  const item = scale.items[index];
  return typeof item === 'string' ? {text: item, options: scale.options} : item;
}

export function category(score, bands) {
  return bands.find(([min, max]) => score >= min && score <= max);
}

export function calculate(scale, answers) {
  const minimum = scale.min ?? 0;
  if (answers.length !== scale.items.length) throw new RangeError('Every question must be answered.');
  const values = Array.from(answers, (answer, index) => {
    const highest = minimum + question(scale, index).options.length - 1;
    if (!Number.isInteger(answer) || answer < minimum || answer > highest) {
      throw new RangeError('Invalid answer.');
    }
    return scale.reverse?.includes(index + 1) ? highest - answer : answer;
  });
  const multiplier = scale.multiplier ?? 1;
  return {
    score: values.reduce((sum, value) => sum + value, 0) * multiplier,
    dimensions: scale.dimensions?.map(dimension => ({
      ...dimension,
      score: dimension.items.reduce((sum, item) => sum + values[item - 1], 0) * multiplier,
    })),
    showSupport: scale.id === 'PHQ-9' && answers[8] > 0,
  };
}
