import { memo } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'
import styles from './Markdown.module.css'

const plugins = [remarkGfm]
const components: Components = {
  a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noreferrer" />,
}

// 글이 같으면 다시 해석하지 않는다. 답변을 받는 동안 이미 끝난 답변까지
// 매번 다시 해석하면 대화가 길 때 페이지가 멈춘다 (#84)
export const Markdown = memo(function Markdown({ children }: { children: string }) {
  return (
    <div className={styles.markdown}>
      <ReactMarkdown remarkPlugins={plugins} components={components}>
        {children}
      </ReactMarkdown>
    </div>
  )
})
