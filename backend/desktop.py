"""Consulta local e inspeção visual do PDF pelo número físico da página."""
import tkinter as tk
from tkinter import ttk
import pypdfium2 as pdf
from PIL import ImageTk

EXAMPLES=[
    'Como o Midd4VC decide para qual veículo enviar um trabalho?',
    'Como o sistema escolhe um veículo para executar uma tarefa?',
    'Como reduzir o consumo de energia ao distribuir tarefas entre veículos?',
    'Como aproveitar carros estacionados para oferecer recursos computacionais?',
    'Por que as grandes empresas de tecnologia usam pouco o Scrum?',
    'Qual o custo de usar veículos em vez de servidores de borda em redes 5G?',
    'Que problemas de segurança e privacidade surgem numa nuvem de veículos?'
]


def launch(c):
    from semantic import Encoder,Search
    root=tk.Tk()
    root.title('Repertório  •  Busca nos artigos')
    root.geometry(f'{min(1320,root.winfo_screenwidth()-60)}x{min(875,root.winfo_screenheight()-95)}')
    root.minsize(830,550)
    root.configure(bg='#f4f5ee')
    style=ttk.Style()
    style.theme_use('clam')
    style.configure('Treeview',rowheight=34,font=('Segoe UI',10),background='white',fieldbackground='white')
    style.map('Treeview',background=[('selected','#155849')],foreground=[('selected','white')])
    style.configure('TButton',padding=7,font=('Segoe UI',10))
    style.configure('Go.TButton',background='#155849',foreground='white')
    style.map('Go.TButton',background=[('active','#237760')])
    def label(parent,s,size=10):
        return tk.Label(parent,text=s,font=('Segoe UI',size,'bold'),bg='#f4f5ee',fg='#164b41',anchor='w')
    label(root,'REPERTÓRIO    /    BUSCA SEMÂNTICA',12).pack(fill='x',padx=20,pady=(16,8))
    bar=tk.Frame(root,bg='#f4f5ee')
    bar.pack(fill='x',padx=20)
    q=ttk.Combobox(bar,values=EXAMPLES,font=('Segoe UI',11))
    q.current(0)
    q.pack(fill='x',side='left',expand=True,ipady=6)
    keys=['Todos os artigos']+sorted({k for _,kind,_,_,k in c.rows() if kind=='document' and k})
    scope=ttk.Combobox(bar,values=keys,state='readonly',width=20)
    scope.current(0)
    scope.pack(side='left',padx=8,ipady=6)
    method=ttk.Combobox(bar,values=['Híbrida','Semântica','Cross-Encoder','Refinada'],state='readonly',width=15)
    method.current(0)
    method.pack(side='left',padx=(0,8),ipady=6)
    status=label(root,'Carregando o modelo local…')
    status.pack(fill='x',padx=20,pady=6)
    body=ttk.Panedwindow(root,orient='horizontal')
    body.pack(expand=True,fill='both',padx=20,pady=(0,16))
    left=tk.Frame(body,bg='#f4f5ee',width=490)
    right=tk.Frame(body,bg='#f4f5ee',width=590)
    body.add(left,weight=4)
    body.add(right,weight=6)
    tree=ttk.Treeview(left,columns=('artigo','pg','score'),show='headings',height=5,selectmode='browse')
    for col,name,w in [('artigo','Chave bibliográfica',182),('pg','Página',65),('score','Cosseno',70)]:
        tree.heading(col,text=name)
        tree.column(col,width=w,minwidth=55)
    tree.pack(fill='x')
    title=label(left,'',11)
    title.configure(wraplength=400,justify='left')
    title.pack(fill='x',pady=(12,6))
    text=tk.Text(left,font=('Georgia',12),wrap='word',padx=12,pady=12,spacing2=4,relief='flat',height=8,width=32)
    text.pack(fill='both',expand=True)
    tools=tk.Frame(left,bg='#f4f5ee')
    tools.pack(fill='x',pady=5)
    toolbar=tk.Frame(right,bg='#f4f5ee')
    toolbar.pack(fill='x')
    pageinfo=label(toolbar,'')
    pageinfo.pack(side='left')
    y=ttk.Scrollbar(right,orient='vertical')
    y.pack(side='right',fill='y')
    x=ttk.Scrollbar(right,orient='horizontal')
    x.pack(side='bottom',fill='x')
    canvas=tk.Canvas(right,bg='#dce3dd',yscrollcommand=y.set,xscrollcommand=x.set,width=330,height=320)
    canvas.pack(fill='both',expand=True)
    y.config(command=canvas.yview)
    x.config(command=canvas.xview)
    canvas.bind('<MouseWheel>',lambda e:canvas.yview_scroll(-int(e.delta/120)*3,'units'))
    hits=[]
    engine=None
    scale=1.0
    def selected():
        return hits[int(tree.selection()[0])] if tree.selection() else None
    def draw(factor=1):
        nonlocal scale
        hit=selected()
        if not hit:return
        scale=max(.65,min(2.8,scale*factor))
        doc=pdf.PdfDocument(c.root/'objects'/digests[hit['item']])
        pg=doc[hit['page']-1]
        try:
            zoom=min(3.5,scale*max(300,canvas.winfo_width()-16)/pg.get_width(),4000/max(pg.get_size()))
            canvas.photo=ImageTk.PhotoImage(pg.render(scale=zoom).to_pil())
            canvas.delete('all')
            canvas.create_image(0,0,anchor='nw',image=canvas.photo)
            canvas.configure(scrollregion=canvas.bbox('all'))
            canvas.yview_moveto(0)
            canvas.xview_moveto(0)
        finally:
            pg.close()
            doc.close()
    def show(event=None):
        hit=selected()
        if not hit:return
        title.config(text=hit['title'],wraplength=max(260,left.winfo_width()-10))
        pageinfo.config(text=f"PDF  ·  página {hit['page']}  ·  {hit['mode']}")
        text.config(state='normal')
        text.delete('1.0','end')
        if 'core' in hit:
            text.tag_configure('core',background='#e1f3ed')
            text.tag_configure('label',foreground='#155849',font=('Segoe UI',10,'bold'))
            if hit['section']:text.insert('end',hit['section']+'\n\n','label')
            if hit['before']:text.insert('end',hit['before']+'\n\n')
            text.insert('end',hit['core'],'core')
            if hit['after']:text.insert('end','\n\n'+hit['after'])
        else:
            text.insert('1.0',hit['text'])
        text.yview_moveto(0)
        text.config(state='disabled')
        draw()
    def copy():
        hit=selected()
        if hit:
            root.clipboard_clear()
            root.clipboard_append('@'+hit['key'])
    def run(event=None):
        if not engine or not q.get().strip():return
        hybrid=method.current()==0
        refined=method.current()==3
        cross=method.current() in (2,3)
        status.config(text='Reordenando trechos da busca híbrida…' if cross else 'Buscando…')
        root.update_idletasks()
        try:
            matches=engine.find(q.get(),5,scope.get() if scope.current() else None,hybrid=hybrid,rerank=cross,refined=refined)
        except Exception as exc:
            status.config(text=str(exc))
            matches=[]
        tree.delete(*tree.get_children())
        tree.heading('score',text='Logit' if cross else ('RRF' if hybrid else 'Cosseno'))
        if not matches:
            hits.clear()
            title.config(text='')
            pageinfo.config(text='')
            canvas.delete('all')
            text.config(state='normal')
            text.delete('1.0','end')
            text.config(state='disabled')
            if status.cget('text').endswith('…'):
                status.config(text='Nenhum trecho disponível para esse filtro.')
            return
        hits[:]=matches
        for i,r in enumerate(hits):
            score=f"{r['rrf']:.5f}" if hybrid else f"{r['score']:.3f}"
            if cross:
                score=f"{r['logit']:.3f}"
            tree.insert('','end',iid=str(i),values=(r['key'] or 'Sem chave',r['page'],score))
        tree.selection_set('0')
        status.config(fg='#923c16' if matches[0].get('insufficient') else '#164b41',
                      text='Possível evidência insuficiente. Verifique o PDF antes de citar.' if matches[0].get('insufficient')
                      else 'Refinada · Trecho principal em verde e contexto ao redor. Confira o PDF.' if refined
                      else 'Cross-Encoder · Maior logit indica maior afinidade prevista. Confira a evidência no PDF.' if cross
                      else 'RRF combina posições por sentido e palavras. Compare as páginas, não as escalas.' if hybrid
                      else 'Cosseno mede semelhança de sentido. Confira a transcrição no PDF.')
    def init():
        nonlocal engine
        try:
            engine=Search(c,Encoder())
            run()
        except Exception as exc:
            status.config(text=str(exc))
    digests=dict(c.db.execute('SELECT item_id,digest FROM current_revision'))
    ttk.Button(bar,text='Buscar',command=run,style='Go.TButton').pack(side='right')
    ttk.Button(tools,text='Copiar chave',command=copy).pack(side='left')
    for s,f in [('Ampliar',1.25),('Reduzir',.8)]:
        ttk.Button(toolbar,text=s,command=lambda value=f:draw(value)).pack(side='right')
    tree.bind('<<TreeviewSelect>>',show)
    scope.bind('<<ComboboxSelected>>',run)
    method.bind('<<ComboboxSelected>>',run)
    q.bind('<Return>',run)
    q.bind('<<ComboboxSelected>>',run)
    q.focus_set()
    root.after(200,init)
    root.mainloop()
