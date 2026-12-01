import { useRef, useState } from 'react';
import { ArrowUpRight, Copy, Download, FileSpreadsheet, FileText, ShieldCheck } from 'lucide-react';
import excelSample from '../../assets/qa_demo_zh_vi.png';
import '../../styles/home-delivery-showcase.css';

const copy = {
  zh: {
    label: '交付示例 · 中越双语',
    title: '在原文档中对照中文和越南语',
    intro: '适合制造业品质检查表、作业指导书和供应商资料。以下是定制交付的示例，具体版式以文件评估为准。',
    imageAlt: '模拟 Excel 品质检查表：同一单元格中文在上、越南语在下，合格率公式保留。',
    imageNote: 'Excel 模拟样表，不含客户资料',
    openSample: '查看大图',
    sampleDownloads: '下载 Excel 模拟样表',
    originalFile: '下载中文原表',
    bilingualFile: '下载中越双语表',
    inquire: '到 Facebook 咨询交付',
    privacy: '在线工具需要上传文件。不能外发的资料，请先约定本地处理和安全收件方式，不要直接上传或在聊天中发送。',
    inquiryTitle: '准备询价信息',
    inquiryIntro: '还不用发文件。复制下面的清单，填写后再联系；此处不会上传或发送任何信息。',
    inquiryFields: [
      '文件格式与数量（例如：2 份 Excel，约 120 格）：',
      '源语言 → 目标语言：',
      '版式要求（例如：同一格上下双语，保留公式）：',
      '期望交付时间及保密要求：',
    ],
    copyInquiry: '复制询价清单',
    copied: '已复制。可在联系时粘贴并填写。',
    copyFallback: '已选中清单，请手动复制。',
    formats: [
      ['Excel', '单元格内上下双语，保留原公式，必要时调整行高。'],
      ['Word', '在正文和表格内追加译文，分页可能变化。'],
      ['文字型 PDF', '保留原文页并附加译文页；扫描件需先评估。'],
    ],
  },
  en: {
    label: 'Delivery example · Chinese–Vietnamese',
    title: 'Compare both languages in one document',
    intro: 'For factory inspection sheets, work instructions and supplier records. These are examples of custom delivery; the final layout depends on the source files.',
    imageAlt: 'Synthetic Excel quality checklist with Chinese above Vietnamese in each cell and the pass-rate formula preserved.',
    imageNote: 'Synthetic Excel sample. No customer data.',
    openSample: 'View full-size sample',
    sampleDownloads: 'Download the synthetic Excel samples',
    originalFile: 'Download Chinese original',
    bilingualFile: 'Download bilingual workbook',
    inquire: 'Ask about delivery on Facebook',
    privacy: 'The online tool requires an upload. If your files cannot be shared, agree on local processing and a safe transfer method first. Do not upload them or send them in chat.',
    inquiryTitle: 'Prepare a quote request',
    inquiryIntro: 'No files needed yet. Copy the checklist, fill it in, and then get in touch. Nothing is uploaded or sent from this page.',
    inquiryFields: [
      'File formats and volume (example: 2 Excel files, about 120 cells):',
      'Source language → target language:',
      'Layout requirements (example: both languages in one cell; keep formulas):',
      'Preferred deadline and confidentiality requirements:',
    ],
    copyInquiry: 'Copy quote checklist',
    copied: 'Copied. Paste and fill it in when you get in touch.',
    copyFallback: 'The checklist is selected. Copy it manually.',
    formats: [
      ['Excel', 'Both languages in one cell. Formulas are retained; row height may increase.'],
      ['Word', 'Translations are added within body paragraphs and tables. Pagination may change.'],
      ['Text-based PDF', 'The original pages are kept and translation pages are added. Scans need a separate review.'],
    ],
  },
  vi: {
    label: 'Mẫu bàn giao · Song ngữ Trung – Việt',
    title: 'Đối chiếu tiếng Trung và tiếng Việt ngay trong tài liệu',
    intro: 'Phù hợp với bảng kiểm tra chất lượng, hướng dẫn công việc và hồ sơ nhà cung cấp. Đây là ví dụ bàn giao theo yêu cầu; bố cục cuối cùng tùy vào tệp gốc.',
    imageAlt: 'Bảng Excel minh họa: tiếng Trung ở trên, tiếng Việt ở dưới trong cùng một ô. Công thức tính tỷ lệ đạt được giữ nguyên.',
    imageNote: 'Mẫu Excel dùng dữ liệu giả lập, không chứa dữ liệu khách hàng.',
    openSample: 'Xem ảnh kích thước đầy đủ',
    sampleDownloads: 'Tải bảng Excel minh họa',
    originalFile: 'Tải Excel gốc tiếng Trung',
    bilingualFile: 'Tải Excel song ngữ',
    inquire: 'Trao đổi về bàn giao qua Facebook',
    privacy: 'Công cụ trực tuyến yêu cầu tải tệp lên. Nếu tài liệu không được phép chia sẻ, hãy thống nhất cách xử lý cục bộ và chuyển tệp an toàn trước; không tải lên hoặc gửi qua tin nhắn.',
    inquiryTitle: 'Chuẩn bị thông tin để nhận báo giá',
    inquiryIntro: 'Chưa cần gửi tệp. Sao chép mẫu, điền thông tin rồi liên hệ. Trang này không tải lên hoặc gửi thông tin nào.',
    inquiryFields: [
      'Định dạng và khối lượng (ví dụ: 2 tệp Excel, khoảng 120 ô):',
      'Ngôn ngữ nguồn → ngôn ngữ đích:',
      'Yêu cầu bố cục (ví dụ: hai ngôn ngữ trong một ô; giữ nguyên công thức):',
      'Thời hạn mong muốn và yêu cầu bảo mật:',
    ],
    copyInquiry: 'Sao chép mẫu yêu cầu báo giá',
    copied: 'Đã sao chép. Hãy dán và điền thông tin khi liên hệ.',
    copyFallback: 'Nội dung đã được chọn. Hãy sao chép thủ công.',
    formats: [
      ['Excel', 'Hai ngôn ngữ trong cùng một ô. Giữ nguyên công thức; có thể tăng chiều cao dòng.'],
      ['Word', 'Bổ sung bản dịch ngay trong đoạn văn và bảng. Số trang có thể thay đổi.'],
      ['PDF có lớp văn bản', 'Giữ trang gốc và bổ sung trang dịch. Bản scan cần được xem xét riêng.'],
    ],
  },
};

const formatIcons = [FileSpreadsheet, FileText, FileText];
const sampleFiles = [
  ['qa_sample_zh.xlsx', 'originalFile'],
  ['qa_sample_zh_vi.xlsx', 'bilingualFile'],
];

function InquiryChecklist({ text }) {
  const field = useRef(null);
  const [feedback, setFeedback] = useState('');
  const template = text.inquiryFields.join('\n');

  async function copyTemplate() {
    try {
      await navigator.clipboard.writeText(template);
      setFeedback('copied');
    } catch {
      field.current?.focus();
      field.current?.select();
      setFeedback('copyFallback');
    }
  }

  return (
    <details className="home-delivery-inquiry">
      <summary>{text.inquiryTitle}</summary>
      <p>{text.inquiryIntro}</p>
      <textarea ref={field} aria-label={text.inquiryTitle} value={template} readOnly rows={5} spellCheck={false} />
      <div className="home-delivery-inquiry-actions">
        <button type="button" onClick={copyTemplate}><Copy size={16} aria-hidden="true" />{text.copyInquiry}</button>
        <span role="status">{feedback && text[feedback]}</span>
      </div>
    </details>
  );
}

export default function DeliveryShowcase({ locale }) {
  const code = String(locale || '').toLowerCase();
  const language = code.startsWith('zh') ? 'zh' : code.startsWith('vi') ? 'vi' : 'en';
  const text = copy[language];

  return (
    <section id="delivery-sample" className="home-delivery homepage-section" aria-labelledby="delivery-sample-title">
      <div className="home-delivery-grid">
        <div>
          <p className="home-delivery-label">{text.label}</p>
          <h2 id="delivery-sample-title">{text.title}</h2>
          <p className="home-delivery-intro">{text.intro}</p>
          <ul className="home-delivery-formats">
            {text.formats.map(([name, detail], index) => {
              const Icon = formatIcons[index];
              return (
                <li key={name}>
                  <Icon size={18} aria-hidden="true" />
                  <div><strong>{name}</strong><p>{detail}</p></div>
                </li>
              );
            })}
          </ul>
        </div>
        <figure className="home-delivery-example">
          <img src={excelSample} width={1200} height={630} decoding="async" alt={text.imageAlt} />
          <div className="home-delivery-downloads" role="group" aria-label={text.sampleDownloads}>
            {sampleFiles.map(([filename, label]) => (
              <a key={filename} href={`${import.meta.env.BASE_URL}samples/${filename}`} download={filename}>
                <Download size={16} aria-hidden="true" />{text[label]}
              </a>
            ))}
          </div>
          <figcaption>
            {text.imageNote}
            <a href={excelSample} target="_blank" rel="noopener noreferrer">
              {text.openSample} <ArrowUpRight size={15} aria-hidden="true" />
            </a>
          </figcaption>
        </figure>
      </div>
      <div className="home-delivery-privacy">
        <ShieldCheck size={22} aria-hidden="true" />
        <p>{text.privacy}</p>
        <a href="https://www.facebook.com/photo/?fbid=2198182297719710" target="_blank" rel="noopener noreferrer">
          {text.inquire} <ArrowUpRight size={15} aria-hidden="true" />
        </a>
      </div>
      <InquiryChecklist key={language} text={text} />
    </section>
  );
}
