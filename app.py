import os
import io
import zipfile
import uuid
import difflib
import re
from datetime import datetime
from collections import Counter
from flask import Flask, render_template, request, redirect, url_for, flash, send_from_directory, abort, send_file
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from dateutil.parser import parse as parse_date

db = SQLAlchemy()
login_manager = LoginManager()

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='student')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    assignments_created = db.relationship('Assignment', backref='teacher', lazy='dynamic')
    submissions = db.relationship('Submission', backref='student', lazy='dynamic')
    
    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
    
    def check_password(self, password):
        return check_password_hash(self.password_hash, password)
    
    def is_teacher(self):
        return self.role == 'teacher'
    
    def is_student(self):
        return self.role == 'student'

class Assignment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text)
    deadline = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    teacher_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    share_token = db.Column(db.String(32), unique=True, nullable=False)
    weight = db.Column(db.Float, default=1.0)
    
    submissions = db.relationship('Submission', backref='assignment', lazy='dynamic', 
                                   cascade='all, delete-orphan')

class Submission(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    assignment_id = db.Column(db.Integer, db.ForeignKey('assignment.id'), nullable=False)
    student_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    content = db.Column(db.Text)
    file_path = db.Column(db.String(500))
    file_name = db.Column(db.String(200))
    submitted_at = db.Column(db.DateTime, default=datetime.utcnow)
    score = db.Column(db.Float)
    feedback = db.Column(db.Text)
    graded_at = db.Column(db.DateTime)
    graded = db.Column(db.Boolean, default=False)
    
    __table_args__ = (db.UniqueConstraint('assignment_id', 'student_id'),)

def create_app():
    app = Flask(__name__)
    app.config.from_object('config.Config')
    
    db.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = 'login'
    login_manager.login_message = '请先登录'
    
    @login_manager.user_loader
    def load_user(user_id):
        return User.query.get(int(user_id))
    
    def allowed_file(filename):
        return '.' in filename and \
               filename.rsplit('.', 1)[1].lower() in app.config['ALLOWED_EXTENSIONS']
    
    def generate_share_token():
        return uuid.uuid4().hex[:16]
    
    def get_submission_stats(assignment, all_students):
        submitted_students = set()
        for submission in assignment.submissions:
            submitted_students.add(submission.student_id)
        
        submitted = len(submitted_students)
        total = len(all_students)
        unsubmitted = total - submitted
        
        return {
            'submitted': submitted,
            'unsubmitted': unsubmitted,
            'total': total
        }
    
    def preprocess_text(text):
        if not text:
            return ''
        text = text.lower()
        text = re.sub(r'[^\w\s]', '', text)
        text = re.sub(r'\s+', ' ', text)
        return text.strip()
    
    def calculate_similarity(text1, text2):
        text1 = preprocess_text(text1)
        text2 = preprocess_text(text2)
        
        if not text1 or not text2:
            return 0.0
        
        if len(text1) < 20 or len(text2) < 20:
            return 0.0
        
        seq_matcher = difflib.SequenceMatcher(None, text1, text2)
        ratio = seq_matcher.ratio()
        
        return round(ratio * 100, 1)
    
    def get_shingle_similarity(text1, text2, k=5):
        text1 = preprocess_text(text1)
        text2 = preprocess_text(text2)
        
        if not text1 or not text2:
            return 0.0
        
        if len(text1) < k or len(text2) < k:
            return calculate_similarity(text1, text2)
        
        def get_shingles(text, k):
            shingles = set()
            for i in range(len(text) - k + 1):
                shingles.add(text[i:i + k])
            return shingles
        
        shingles1 = get_shingles(text1, k)
        shingles2 = get_shingles(text2, k)
        
        if not shingles1 or not shingles2:
            return 0.0
        
        intersection = len(shingles1 & shingles2)
        union = len(shingles1 | shingles2)
        
        if union == 0:
            return 0.0
        
        jaccard = intersection / union
        return round(jaccard * 100, 1)
    
    def detect_plagiarism(submissions, threshold=60.0):
        results = []
        submission_list = []
        
        for submission in submissions:
            if submission.content and len(submission.content.strip()) > 10:
                student = User.query.get(submission.student_id)
                submission_list.append({
                    'submission': submission,
                    'student': student,
                    'content': submission.content
                })
        
        n = len(submission_list)
        for i in range(n):
            for j in range(i + 1, n):
                s1 = submission_list[i]
                s2 = submission_list[j]
                
                seq_sim = calculate_similarity(s1['content'], s2['content'])
                shingle_sim = get_shingle_similarity(s1['content'], s2['content'])
                avg_sim = round((seq_sim + shingle_sim) / 2, 1)
                
                if avg_sim >= threshold:
                    results.append({
                        'student1': s1['student'].username,
                        'student2': s2['student'].username,
                        'submission1_id': s1['submission'].id,
                        'submission2_id': s2['submission'].id,
                        'similarity': avg_sim,
                        'seq_similarity': seq_sim,
                        'shingle_similarity': shingle_sim,
                        'level': 'high' if avg_sim >= 80 else 'medium'
                    })
        
        results.sort(key=lambda x: x['similarity'], reverse=True)
        return results
    
    def calculate_final_grade(student_id, teacher_id):
        submissions = Submission.query.filter_by(student_id=student_id).all()
        
        total_weight = 0.0
        weighted_sum = 0.0
        graded_count = 0
        
        assignment_scores = []
        
        for submission in submissions:
            assignment = Assignment.query.get(submission.assignment_id)
            if assignment.teacher_id != teacher_id:
                continue
            
            weight = assignment.weight or 1.0
            
            if submission.graded and submission.score is not None:
                total_weight += weight
                weighted_sum += submission.score * weight
                graded_count += 1
                
                assignment_scores.append({
                    'assignment_title': assignment.title,
                    'score': submission.score,
                    'weight': weight,
                    'weighted_score': round(submission.score * weight, 1)
                })
            else:
                assignment_scores.append({
                    'assignment_title': assignment.title,
                    'score': None,
                    'weight': weight,
                    'weighted_score': None
                })
        
        final_grade = None
        if total_weight > 0:
            final_grade = round(weighted_sum / total_weight, 1)
        
        return {
            'final_grade': final_grade,
            'total_weight': total_weight,
            'graded_count': graded_count,
            'assignment_scores': assignment_scores
        }
    
    @app.route('/')
    def index():
        if current_user.is_authenticated:
            if current_user.is_teacher():
                return redirect(url_for('teacher_dashboard'))
            else:
                return redirect(url_for('student_dashboard'))
        return redirect(url_for('login'))
    
    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for('index'))
        
        if request.method == 'POST':
            username = request.form.get('username', '').strip()
            password = request.form.get('password', '')
            
            if not username or not password:
                flash('请填写用户名和密码', 'danger')
                return render_template('login.html')
            
            user = User.query.filter_by(username=username).first()
            
            if user and user.check_password(password):
                login_user(user, remember=True)
                next_page = request.args.get('next')
                return redirect(next_page or url_for('index'))
            else:
                flash('用户名或密码错误', 'danger')
        
        return render_template('login.html')
    
    @app.route('/register', methods=['GET', 'POST'])
    def register():
        if current_user.is_authenticated:
            return redirect(url_for('index'))
        
        if request.method == 'POST':
            username = request.form.get('username', '').strip()
            password = request.form.get('password', '')
            role = request.form.get('role', 'student')
            
            if not username or not password:
                flash('请填写用户名和密码', 'danger')
                return render_template('register.html')
            
            if len(username) < 2:
                flash('用户名至少需要2个字符', 'danger')
                return render_template('register.html')
            
            if len(password) < 4:
                flash('密码至少需要4个字符', 'danger')
                return render_template('register.html')
            
            if User.query.filter_by(username=username).first():
                flash('用户名已存在', 'danger')
                return render_template('register.html')
            
            user = User(username=username, role=role)
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            
            flash('注册成功，请登录', 'success')
            return redirect(url_for('login'))
        
        return render_template('register.html')
    
    @app.route('/logout')
    @login_required
    def logout():
        logout_user()
        flash('已退出登录', 'info')
        return redirect(url_for('login'))
    
    @app.route('/teacher')
    @login_required
    def teacher_dashboard():
        if not current_user.is_teacher():
            abort(403)
        
        assignments = Assignment.query.filter_by(teacher_id=current_user.id).order_by(
            Assignment.created_at.desc()
        ).all()
        
        all_students = User.query.filter_by(role='student').all()
        
        assignments_with_stats = []
        for assignment in assignments:
            stats = get_submission_stats(assignment, all_students)
            assignments_with_stats.append({
                'assignment': assignment,
                'stats': stats,
                'is_overdue': datetime.utcnow() > assignment.deadline
            })
        
        return render_template('teacher_dashboard.html', 
                              assignments=assignments_with_stats)
    
    @app.route('/teacher/assignment/create', methods=['GET', 'POST'])
    @login_required
    def create_assignment():
        if not current_user.is_teacher():
            abort(403)
        
        if request.method == 'POST':
            title = request.form.get('title', '').strip()
            description = request.form.get('description', '').strip()
            deadline_str = request.form.get('deadline', '')
            weight_str = request.form.get('weight', '1.0')
            
            if not title:
                flash('请填写作业标题', 'danger')
                return render_template('create_assignment.html')
            
            if not deadline_str:
                flash('请设置截止时间', 'danger')
                return render_template('create_assignment.html')
            
            try:
                deadline = parse_date(deadline_str)
            except:
                flash('截止时间格式不正确', 'danger')
                return render_template('create_assignment.html')
            
            if deadline <= datetime.utcnow():
                flash('截止时间不能早于当前时间', 'danger')
                return render_template('create_assignment.html')
            
            try:
                weight = float(weight_str)
                if weight <= 0:
                    weight = 1.0
            except:
                weight = 1.0
            
            share_token = generate_share_token()
            while Assignment.query.filter_by(share_token=share_token).first():
                share_token = generate_share_token()
            
            assignment = Assignment(
                title=title,
                description=description,
                deadline=deadline,
                teacher_id=current_user.id,
                share_token=share_token,
                weight=weight
            )
            db.session.add(assignment)
            db.session.commit()
            
            flash('作业创建成功！', 'success')
            return redirect(url_for('teacher_dashboard'))
        
        return render_template('create_assignment.html')
    
    @app.route('/teacher/assignment/<int:assignment_id>/edit', methods=['GET', 'POST'])
    @login_required
    def edit_assignment(assignment_id):
        if not current_user.is_teacher():
            abort(403)
        
        assignment = Assignment.query.get_or_404(assignment_id)
        
        if assignment.teacher_id != current_user.id:
            abort(403)
        
        if request.method == 'POST':
            title = request.form.get('title', '').strip()
            description = request.form.get('description', '').strip()
            deadline_str = request.form.get('deadline', '')
            weight_str = request.form.get('weight', '1.0')
            
            if not title:
                flash('请填写作业标题', 'danger')
                return render_template('edit_assignment.html', assignment=assignment)
            
            if not deadline_str:
                flash('请设置截止时间', 'danger')
                return render_template('edit_assignment.html', assignment=assignment)
            
            try:
                deadline = parse_date(deadline_str)
            except:
                flash('截止时间格式不正确', 'danger')
                return render_template('edit_assignment.html', assignment=assignment)
            
            try:
                weight = float(weight_str)
                if weight <= 0:
                    weight = 1.0
            except:
                weight = 1.0
            
            assignment.title = title
            assignment.description = description
            assignment.deadline = deadline
            assignment.weight = weight
            
            db.session.commit()
            flash('作业修改成功！', 'success')
            return redirect(url_for('view_assignment', assignment_id=assignment.id))
        
        return render_template('edit_assignment.html', assignment=assignment)
    
    @app.route('/teacher/assignment/<int:assignment_id>')
    @login_required
    def view_assignment(assignment_id):
        if not current_user.is_teacher():
            abort(403)
        
        assignment = Assignment.query.get_or_404(assignment_id)
        
        if assignment.teacher_id != current_user.id:
            abort(403)
        
        all_students = User.query.filter_by(role='student').all()
        
        submissions = Submission.query.filter_by(assignment_id=assignment_id).all()
        
        submitted_student_ids = {s.student_id for s in submissions}
        
        student_submissions = []
        for student in all_students:
            submission = next((s for s in submissions if s.student_id == student.id), None)
            student_submissions.append({
                'student': student,
                'submission': submission,
                'submitted': submission is not None,
                'graded': submission.graded if submission else False
            })
        
        stats = get_submission_stats(assignment, all_students)
        
        return render_template('view_assignment.html',
                              assignment=assignment,
                              student_submissions=student_submissions,
                              stats=stats,
                              is_overdue=datetime.utcnow() > assignment.deadline)
    
    @app.route('/teacher/submission/<int:submission_id>', methods=['GET', 'POST'])
    @login_required
    def grade_submission(submission_id):
        if not current_user.is_teacher():
            abort(403)
        
        submission = Submission.query.get_or_404(submission_id)
        assignment = Assignment.query.get(submission.assignment_id)
        
        if assignment.teacher_id != current_user.id:
            abort(403)
        
        student = User.query.get(submission.student_id)
        
        if request.method == 'POST':
            score_str = request.form.get('score', '')
            feedback = request.form.get('feedback', '').strip()
            
            if score_str:
                try:
                    score = float(score_str)
                    if score < 0 or score > 100:
                        flash('分数必须在0-100之间', 'danger')
                        return render_template('grade_submission.html',
                                              submission=submission,
                                              assignment=assignment,
                                              student=student)
                    submission.score = score
                except ValueError:
                    flash('分数格式不正确', 'danger')
                    return render_template('grade_submission.html',
                                          submission=submission,
                                          assignment=assignment,
                                          student=student)
            
            submission.feedback = feedback
            submission.graded = True
            submission.graded_at = datetime.utcnow()
            
            db.session.commit()
            flash('批改完成！', 'success')
            return redirect(url_for('view_assignment', assignment_id=assignment.id))
        
        return render_template('grade_submission.html',
                              submission=submission,
                              assignment=assignment,
                              student=student)
    
    @app.route('/teacher/assignment/<int:assignment_id>/link')
    @login_required
    def get_assignment_link(assignment_id):
        if not current_user.is_teacher():
            abort(403)
        
        assignment = Assignment.query.get_or_404(assignment_id)
        
        if assignment.teacher_id != current_user.id:
            abort(403)
        
        share_link = url_for('submit_assignment', token=assignment.share_token, _external=True)
        
        return render_template('show_link.html',
                              assignment=assignment,
                              share_link=share_link)
    
    @app.route('/student')
    @login_required
    def student_dashboard():
        if not current_user.is_student():
            abort(403)
        
        submissions = Submission.query.filter_by(student_id=current_user.id).all()
        
        assignment_ids = {s.assignment_id for s in submissions}
        
        all_assignments = Assignment.query.all()
        
        student_assignments = []
        for assignment in all_assignments:
            submission = next((s for s in submissions if s.assignment_id == assignment.id), None)
            student_assignments.append({
                'assignment': assignment,
                'submission': submission,
                'submitted': submission is not None,
                'graded': submission.graded if submission else False,
                'is_overdue': datetime.utcnow() > assignment.deadline
            })
        
        return render_template('student_dashboard.html',
                              assignments=student_assignments)
    
    @app.route('/submit/<token>', methods=['GET', 'POST'])
    def submit_assignment(token):
        assignment = Assignment.query.filter_by(share_token=token).first_or_404()
        
        is_overdue = datetime.utcnow() > assignment.deadline
        
        existing_submission = None
        if current_user.is_authenticated and current_user.is_student():
            existing_submission = Submission.query.filter_by(
                assignment_id=assignment.id,
                student_id=current_user.id
            ).first()
        
        if request.method == 'POST':
            if not current_user.is_authenticated:
                flash('请先登录后再提交作业', 'danger')
                return redirect(url_for('login', next=request.url))
            
            if not current_user.is_student():
                flash('只有学生可以提交作业', 'danger')
                return redirect(url_for('index'))
            
            if is_overdue:
                flash('作业已截止，无法提交或修改', 'danger')
                return render_template('submit_assignment.html',
                                      assignment=assignment,
                                      is_overdue=is_overdue,
                                      existing_submission=existing_submission)
            
            content = request.form.get('content', '').strip()
            file = request.files.get('file')
            
            file_path = None
            file_name = None
            
            if file and file.filename:
                if not allowed_file(file.filename):
                    flash('不支持的文件格式', 'danger')
                    return render_template('submit_assignment.html',
                                          assignment=assignment,
                                          is_overdue=is_overdue,
                                          existing_submission=existing_submission)
                
                filename = secure_filename(file.filename)
                unique_filename = f"{uuid.uuid4().hex}_{filename}"
                file_path = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
                
                if not os.path.exists(app.config['UPLOAD_FOLDER']):
                    os.makedirs(app.config['UPLOAD_FOLDER'])
                
                file.save(file_path)
                file_name = filename
            
            if existing_submission:
                existing_submission.content = content
                if file_path:
                    if existing_submission.file_path:
                        try:
                            os.remove(existing_submission.file_path)
                        except:
                            pass
                    existing_submission.file_path = file_path
                    existing_submission.file_name = file_name
                existing_submission.submitted_at = datetime.utcnow()
                existing_submission.graded = False
                existing_submission.score = None
                existing_submission.feedback = None
                existing_submission.graded_at = None
            else:
                submission = Submission(
                    assignment_id=assignment.id,
                    student_id=current_user.id,
                    content=content,
                    file_path=file_path,
                    file_name=file_name
                )
                db.session.add(submission)
            
            db.session.commit()
            flash('作业提交成功！', 'success')
            return redirect(url_for('student_dashboard'))
        
        return render_template('submit_assignment.html',
                              assignment=assignment,
                              is_overdue=is_overdue,
                              existing_submission=existing_submission)
    
    @app.route('/student/submission/<int:submission_id>')
    @login_required
    def view_my_submission(submission_id):
        if not current_user.is_student():
            abort(403)
        
        submission = Submission.query.get_or_404(submission_id)
        
        if submission.student_id != current_user.id:
            abort(403)
        
        assignment = Assignment.query.get(submission.assignment_id)
        teacher = User.query.get(assignment.teacher_id)
        
        return render_template('view_my_submission.html',
                              submission=submission,
                              assignment=assignment,
                              teacher=teacher,
                              datetime=datetime)
    
    @app.route('/uploads/<filename>')
    @login_required
    def download_file(filename):
        submission = Submission.query.filter_by(file_path=os.path.join(app.config['UPLOAD_FOLDER'], filename)).first()
        
        if not submission:
            abort(404)
        
        assignment = Assignment.query.get(submission.assignment_id)
        
        if current_user.is_student():
            if submission.student_id != current_user.id:
                abort(403)
        elif current_user.is_teacher():
            if assignment.teacher_id != current_user.id:
                abort(403)
        else:
            abort(403)
        
        return send_from_directory(app.config['UPLOAD_FOLDER'], filename, as_attachment=True, download_name=submission.file_name)
    
    @app.route('/teacher/assignment/<int:assignment_id>/similarity')
    @login_required
    def check_similarity(assignment_id):
        if not current_user.is_teacher():
            abort(403)
        
        assignment = Assignment.query.get_or_404(assignment_id)
        
        if assignment.teacher_id != current_user.id:
            abort(403)
        
        submissions = Submission.query.filter_by(assignment_id=assignment_id).all()
        
        threshold = request.args.get('threshold', 60.0)
        try:
            threshold = float(threshold)
        except:
            threshold = 60.0
        
        plagiarism_results = detect_plagiarism(submissions, threshold)
        
        return render_template('similarity_check.html',
                              assignment=assignment,
                              plagiarism_results=plagiarism_results,
                              threshold=threshold,
                              submission_count=len([s for s in submissions if s.content and len(s.content.strip()) > 10]))
    
    @app.route('/teacher/assignment/<int:assignment_id>/download_all')
    @login_required
    def download_all_submissions(assignment_id):
        if not current_user.is_teacher():
            abort(403)
        
        assignment = Assignment.query.get_or_404(assignment_id)
        
        if assignment.teacher_id != current_user.id:
            abort(403)
        
        submissions = Submission.query.filter_by(assignment_id=assignment_id).all()
        
        memory_file = io.BytesIO()
        
        with zipfile.ZipFile(memory_file, 'w', zipfile.ZIP_DEFLATED) as zf:
            for submission in submissions:
                student = User.query.get(submission.student_id)
                student_name = student.username
                
                if submission.content:
                    content_filename = f"{student_name}_内容.txt"
                    zf.writestr(content_filename, submission.content.encode('utf-8'))
                
                if submission.file_path and os.path.exists(submission.file_path):
                    ext = os.path.splitext(submission.file_name)[1] if submission.file_name else ''
                    file_filename = f"{student_name}_附件{ext}"
                    zf.write(submission.file_path, file_filename)
        
        memory_file.seek(0)
        
        safe_title = re.sub(r'[^\w\s-]', '', assignment.title)
        safe_title = re.sub(r'[-\s]+', '_', safe_title).strip('-_')
        
        return send_file(
            memory_file,
            mimetype='application/zip',
            as_attachment=True,
            download_name=f"{safe_title}_作业提交.zip"
        )
    
    @app.route('/teacher/overview')
    @login_required
    def teacher_overview():
        if not current_user.is_teacher():
            abort(403)
        
        students = User.query.filter_by(role='student').all()
        assignments = Assignment.query.filter_by(teacher_id=current_user.id).order_by(
            Assignment.created_at.desc()
        ).all()
        
        student_grades = []
        for student in students:
            grade_info = calculate_final_grade(student.id, current_user.id)
            student_grades.append({
                'student': student,
                'final_grade': grade_info['final_grade'],
                'total_weight': grade_info['total_weight'],
                'graded_count': grade_info['graded_count'],
                'assignment_scores': grade_info['assignment_scores']
            })
        
        student_grades.sort(key=lambda x: (x['final_grade'] is not None, x['final_grade']), reverse=True)
        
        assignment_weights = []
        total_weight = 0.0
        for assignment in assignments:
            weight = assignment.weight or 1.0
            total_weight += weight
            assignment_weights.append({
                'assignment': assignment,
                'weight': weight,
                'percentage': round((weight / total_weight * 100), 1) if total_weight > 0 else 0
            })
        
        return render_template('teacher_overview.html',
                              student_grades=student_grades,
                              assignments=assignments,
                              assignment_weights=assignment_weights,
                              total_weight=total_weight)
    
    @app.route('/student/overview')
    @login_required
    def student_overview():
        if not current_user.is_student():
            abort(403)
        
        teachers = User.query.filter_by(role='teacher').all()
        
        teacher_grades = []
        for teacher in teachers:
            grade_info = calculate_final_grade(current_user.id, teacher.id)
            if grade_info['assignment_scores']:
                teacher_grades.append({
                    'teacher': teacher,
                    'final_grade': grade_info['final_grade'],
                    'total_weight': grade_info['total_weight'],
                    'graded_count': grade_info['graded_count'],
                    'assignment_scores': grade_info['assignment_scores']
                })
        
        return render_template('student_overview.html',
                              teacher_grades=teacher_grades)
    
    @app.errorhandler(403)
    def forbidden_error(error):
        return render_template('error.html', error='无权限访问'), 403
    
    @app.errorhandler(404)
    def not_found_error(error):
        return render_template('error.html', error='页面不存在'), 404
    
    @app.errorhandler(500)
    def internal_error(error):
        db.session.rollback()
        return render_template('error.html', error='服务器内部错误'), 500
    
    return app

def init_db(app):
    with app.app_context():
        db.create_all()
        
        if not User.query.filter_by(username='teacher').first():
            teacher = User(username='teacher', role='teacher')
            teacher.set_password('123456')
            db.session.add(teacher)
        
        if not User.query.filter_by(username='student1').first():
            student1 = User(username='student1', role='student')
            student1.set_password('123456')
            db.session.add(student1)
        
        if not User.query.filter_by(username='student2').first():
            student2 = User(username='student2', role='student')
            student2.set_password('123456')
            db.session.add(student2)
        
        db.session.commit()

if __name__ == '__main__':
    app = create_app()
    init_db(app)
    app.run(debug=True, host='0.0.0.0', port=5000)
