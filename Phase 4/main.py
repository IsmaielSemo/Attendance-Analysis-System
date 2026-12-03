# main.py -> Main file to start running

import os
import re
from datetime import datetime, timedelta

from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    session,
    flash,
    send_file
)

from flask_wtf.csrf import CSRFProtect, CSRFError

# --- YOUR BUSINESS & DATABASE LOGIC ---
from attendance import (
    clean_records,
    format_records,
    create_daily_summary,
    create_overall_summary,
    employee_statistics,
    detect_missing_pairs,
    calculate_time_inside
)

from ml import top_anomalies
from excel_export import export_excel
from pdf_export import export_pdf
import database as db
import upload_excel
import push_data_hr
import push_data_admin


app = Flask(__name__)

# Security Hardening: Fetch secret key from environment, fallback to dev key
app.secret_key = os.environ.get(
    "FLASK_SECRET_KEY",
    "super_secret_enterprise_development_key"
)

# CSRF Protection
csrf = CSRFProtect(app)
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(minutes=15)


@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    flash(
        "Your session expired due to inactivity. Please log in again.",
        "warning"
    )
    return redirect(url_for('login'))


def log_to_database(username, action_type, details):
    try:
        conn = db.get_auth_connection()
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT INTO audit_logs (username, action_type, details)
            VALUES (?, ?, ?)
            """,
            (username, action_type, details)
        )

        conn.commit()
        conn.close()

    except Exception as e:
        print(f"AUDIT LOG FAILED: {str(e)}")


def validate_username(username):
    if len(username) < 4:
        return False, "Username must be at least 4 characters long."

    if " " in username:
        return False, "Username cannot contain spaces."

    if not re.match(r"^[A-Za-z]", username):
        return False, "Username must start with a letter."

    return True, ""


def validate_password(password, username):
    if password == username:
        return False, "Password cannot be the same as the username."

    if len(password) < 4:
        return False, "Password must be at least 4 characters long."

    if " " in password:
        return False, "Password cannot contain spaces."

    if not re.match(r"^[A-Za-z]", password):
        return False, "Password must start with a letter."

    if not re.search(r"[a-z]", password):
        return False, "Password must contain at least 1 lowercase letter."

    if not re.search(r"[A-Z]", password):
        return False, "Password must contain at least 1 uppercase letter."

    if not re.search(r"[0-9]", password):
        return False, "Password must contain at least 1 number."

    return True, ""


@app.before_request
def make_session_permanent():
    session.permanent = True


@app.route("/")
def home():
    return redirect(url_for("dashboard"))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form['username']
        password_attempt = request.form['password']

        conn = db.get_auth_connection()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT user_id, username, password_hash, role
            FROM dbo.users
            WHERE username = ?
            """,
            (username,)
        )

        user = cursor.fetchone()
        conn.close()

        if user and user[1] == username and user[2] == password_attempt:
            session['user_id'] = user[0]
            session['user'] = user[1]
            session['role'] = str(user[3]).strip()

            log_to_database(
                username,
                "LOGIN",
                "User authenticated via database."
            )

            return redirect(url_for('dashboard'))

        else:
            flash("Invalid credentials.", "danger")

            log_to_database(
                username,
                "FAILED_LOGIN",
                "Invalid password or case-mismatched attempt."
            )

    return render_template('login.html')


@app.route('/changepassword', methods=['GET', 'POST'])
def changepassword():
    if "user" not in session:
        flash(
            "You must be logged in to change your password.",
            "warning"
        )
        return redirect(url_for("login"))

    username = session["user"]

    if request.method == 'POST':
        new_password = request.form.get(
            'new_password',
            ''
        ).strip()

        confirm_password = request.form.get(
            'confirm_password',
            ''
        ).strip()

        if not new_password or not confirm_password:
            flash("All fields are required.", "danger")
            return redirect(url_for('changepassword'))

        if new_password != confirm_password:
            flash(
                "New passwords do not match.",
                "danger"
            )
            return redirect(url_for('changepassword'))

        is_valid, pwd_error_msg = validate_password(
            new_password,
            username
        )

        if not is_valid:
            flash(pwd_error_msg, "danger")
            return redirect(url_for('changepassword'))

        conn = db.get_auth_connection()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT user_id, password_hash
            FROM users
            WHERE username = ?
            """,
            (username,)
        )

        user = cursor.fetchone()

        if not user:
            flash("User not found.", "danger")
            conn.close()
            return redirect(url_for('changepassword'))

        if user[1] == new_password:
            flash(
                "New password cannot be the same as the old password.",
                "danger"
            )
            conn.close()
            return redirect(url_for('changepassword'))

        cursor.execute(
            """
            UPDATE users
            SET password_hash = ?
            WHERE username = ?
            """,
            (new_password, username)
        )

        conn.commit()
        conn.close()

        log_to_database(
            username,
            "CHANGE_PASSWORD",
            "User securely updated their password."
        )

        session.clear()

        flash(
            "PASSWORD UPDATED: Your password has been successfully changed. Please log in.",
            "success"
        )

        return redirect(url_for('login'))

    return render_template('changepassword.html')


@app.route("/logout")
def logout():
    if "user" in session:
        log_to_database(
            session["user"],
            "LOGOUT",
            "User safely terminated session."
        )

    session.pop("user", None)
    session.pop("role", None)
    session.pop("user_id", None)

    return redirect(url_for("login"))


@app.route('/admin', methods=['GET', 'POST'])
def admin_dashboard():
    current_user_role = str(
        session.get("role", "")
    ).strip()

    if (
        "user" not in session
        or current_user_role.lower() not in ["admin", "superadmin"]
    ):
        flash(
            "Access Denied. You do not have administrator privileges.",
            "danger"
        )
        return redirect(url_for("dashboard"))

    conn = db.get_auth_connection()
    cursor = conn.cursor()

    current_sort = request.args.get(
        'sort',
        'id_asc'
    )

    if request.method == 'POST':
        action = request.form.get("action")

        if action == "create_user":
            new_username = request.form.get(
                'new_username',
                ''
            ).strip()

            new_password = request.form.get(
                'new_password',
                ''
            ).strip()

            confirm_password = request.form.get(
                'confirm_password',
                ''
            ).strip()

            new_role = request.form.get(
                'new_role',
                ''
            ).strip()

            if (
                not new_username
                or not new_password
                or not confirm_password
                or not new_role
            ):
                flash(
                    "All fields are required to create a user.",
                    "danger"
                )

            elif new_password != confirm_password:
                flash(
                    "The passwords do not match. Please try again.",
                    "danger"
                )

            elif (
                new_role.lower() == "superadmin"
                and current_user_role.lower() != "superadmin"
            ):
                flash(
                    "Security Alert: Only SuperAdmins can create other SuperAdmin accounts.",
                    "danger"
                )

            else:
                is_valid_user, user_error_msg = validate_username(
                    new_username
                )

                is_valid_pwd, pwd_error_msg = validate_password(
                    new_password,
                    new_username
                )

                if not is_valid_user:
                    flash(user_error_msg, "danger")

                elif not is_valid_pwd:
                    flash(pwd_error_msg, "danger")

                else:
                    can_create_user = True

                    if new_role.lower() == "superadmin":
                        cursor.execute(
                            """
                            SELECT COUNT(*)
                            FROM users
                            WHERE LOWER(role) = 'superadmin'
                            """
                        )

                        if cursor.fetchone()[0] >= 1:
                            flash(
                                "System Policy: Only one SuperAdmin account can exist in the database.",
                                "danger"
                            )
                            can_create_user = False

                    if can_create_user:
                        cursor.execute(
                            """
                            SELECT user_id
                            FROM users
                            WHERE username COLLATE SQL_Latin1_General_CP1_CS_AS = ?
                            """,
                            (new_username,)
                        )

                        if cursor.fetchone():
                            flash(
                                "That username already exists. Choose another.",
                                "warning"
                            )

                        else:
                            cursor.execute(
                                """
                                INSERT INTO users
                                (username, password_hash, role)
                                VALUES (?, ?, ?)
                                """,
                                (
                                    new_username,
                                    new_password,
                                    new_role
                                )
                            )

                            conn.commit()

                            log_to_database(
                                session["user"],
                                "ADMIN_CREATE_USER",
                                f"{current_user_role} created new {new_role}: {new_username}"
                            )

                            flash(
                                f"User '{new_username}' successfully created!",
                                "success"
                            )

        elif action == "change_username":
            old_username = request.form.get(
                'old_username',
                ''
            ).strip()

            new_username = request.form.get(
                'new_username',
                ''
            ).strip()

            if not old_username or not new_username:
                flash(
                    "Both current and new usernames are required.",
                    "danger"
                )

            elif old_username == new_username:
                flash(
                    "New username must be different from the old one.",
                    "warning"
                )

            else:
                cursor.execute(
                    """
                    SELECT role
                    FROM users
                    WHERE username = ?
                    """,
                    (old_username,)
                )

                target = cursor.fetchone()

                if (
                    target
                    and target[0].lower() in ["admin", "superadmin"]
                    and current_user_role.lower() != "superadmin"
                ):
                    flash(
                        "Security Alert: You do not have permission to rename Administrative accounts.",
                        "danger"
                    )

                else:
                    is_valid_user, user_error_msg = validate_username(
                        new_username
                    )

                    if not is_valid_user:
                        flash(user_error_msg, "danger")

                    else:
                        cursor.execute(
                            """
                            SELECT user_id
                            FROM users
                            WHERE username = ? AND username != ?
                            """,
                            (
                                new_username,
                                old_username
                            )
                        )

                        if cursor.fetchone():
                            flash(
                                f"The username '{new_username}' is already taken.",
                                "warning"
                            )

                        else:
                            cursor.execute(
                                """
                                UPDATE users
                                SET username = ?
                                WHERE username = ?
                                """,
                                (
                                    new_username,
                                    old_username
                                )
                            )

                            conn.commit()

                            log_to_database(
                                session["user"],
                                "ADMIN_CHANGE_USERNAME",
                                f"{current_user_role} renamed '{old_username}' to '{new_username}'"
                            )

                            flash(
                                f"Successfully changed username from '{old_username}' to '{new_username}'.",
                                "success"
                            )

        elif action == "delete_user":
            target_user_id = request.form.get(
                'target_user_id',
                ''
            ).strip()

            if str(target_user_id) == str(session.get("user_id")):
                flash(
                    "CRITICAL: You cannot delete your own account!",
                    "danger"
                )

            else:
                cursor.execute(
                    """
                    SELECT username, role
                    FROM users
                    WHERE user_id = ?
                    """,
                    (target_user_id,)
                )

                user_to_delete = cursor.fetchone()

                if user_to_delete:
                    deleted_username = user_to_delete[0]
                    target_role = user_to_delete[1]

                    if (
                        target_role.lower() == "superadmin"
                        and current_user_role.lower() != "superadmin"
                    ):
                        flash(
                            "Security Alert: You do not have permission to delete SuperAdmin accounts.",
                            "danger"
                        )

                        log_to_database(
                            session["user"],
                            "FAILED_DELETE_ATTEMPT",
                            f"Standard Admin tried to delete higher role: {deleted_username}"
                        )

                    elif (
                        target_role.lower() == "admin"
                        and current_user_role.lower() != "superadmin"
                    ):
                        flash(
                            "Security Alert: You do not have permission to delete other Admin accounts.",
                            "danger"
                        )

                        log_to_database(
                            session["user"],
                            "FAILED_DELETE_ATTEMPT",
                            f"Standard Admin tried to delete peer role: {deleted_username}"
                        )

                    else:
                        cursor.execute(
                            """
                            DELETE FROM users
                            WHERE user_id = ?
                            """,
                            (target_user_id,)
                        )

                        conn.commit()

                        log_to_database(
                            session["user"],
                            "ADMIN_DELETE_USER",
                            f"{current_user_role} deleted {target_role}: {deleted_username} (ID: {target_user_id})"
                        )

                        flash(
                            f"{target_role} '{deleted_username}' has been permanently deleted.",
                            "success"
                        )

                else:
                    flash(
                        "Error: User could not be found.",
                        "danger"
                    )

        return redirect(
            url_for(
                'admin_dashboard',
                sort=current_sort
            )
        )

    if current_sort == 'id_desc':
        order_query = "ORDER BY user_id DESC"

    elif current_sort == 'role_admin':
        order_query = """
            ORDER BY
                CASE role
                    WHEN 'SuperAdmin' THEN 1
                    WHEN 'Admin' THEN 2
                    ELSE 3
                END ASC,
                user_id ASC
        """

    elif current_sort == 'role_hr':
        order_query = """
            ORDER BY
                CASE role
                    WHEN 'HR' THEN 1
                    WHEN 'SuperAdmin' THEN 2
                    WHEN 'Admin' THEN 3
                    ELSE 4
                END ASC,
                user_id ASC
        """

    elif current_sort == 'role_user':
        order_query = """
            ORDER BY
                CASE role
                    WHEN 'Normal' THEN 1
                    WHEN 'User' THEN 1
                    WHEN 'Admin' THEN 2
                    ELSE 3
                END ASC,
                user_id ASC
        """

    else:
        order_query = "ORDER BY user_id ASC"

    cursor.execute(
        f"""
        SELECT user_id, username, role
        FROM dbo.users
        {order_query}
        """
    )

    all_users = cursor.fetchall()
    conn.close()

    return render_template(
        'admin_dashboard.html',
        users=all_users,
        current_sort=current_sort
    )


@app.route("/dashboard", methods=["GET", "POST"])
def dashboard():
    if "user" not in session:
        return redirect(url_for("login"))

    current_user_role = str(
        session.get("role", "User")
    ).strip()

    privileged_roles = [
        "superadmin",
        "admin",
        "hr",
        "hr employee"
    ]

    is_privileged = (
        current_user_role.lower() in privileged_roles
    )

    push_privileged_roles = [
        "superadmin",
        "admin"
    ]

    is_push_privileged = (
        current_user_role.lower() in push_privileged_roles
    )

    # ----------------------------------------------------------
    # 1. INITIALIZE DASHBOARD DATA
    # ----------------------------------------------------------

    stats = None
    transactions = []
    daily_summary = []
    time_inside_data = []
    summary = []
    statistics_data = {}
    warnings = []
    anomalies = []
    chart_labels = []
    chart_data_in = []
    chart_data_out = []

    today = datetime.now()
    yesterday = today - timedelta(days=1)

    start_date_val = yesterday.strftime("%m/%d/%Y")
    end_date_val = today.strftime("%m/%d/%Y")

    selected_badge = "All"

    # Empty selected_locations means all locations.
    selected_locations = []

    # ----------------------------------------------------------
    # 2. LOAD BADGES
    # ----------------------------------------------------------

    try:
        badge_list = db.get_unique_badges()

    except Exception as e:
        print(f"Error loading badges for dropdown: {e}")
        badge_list = []

    # ----------------------------------------------------------
    # 3. LOAD AVAILABLE LOCATIONS
    # ----------------------------------------------------------

    try:
        location_list = db.get_unique_locations()

    except Exception as e:
        print(f"Error loading locations for dropdown: {e}")
        location_list = []

    # ----------------------------------------------------------
    # 4. HANDLE POST REQUESTS
    # ----------------------------------------------------------

    if request.method == "POST":

        action = request.form.get("action")

        # ------------------------------------------------------
        # SECURITY RESTRICTIONS
        # ------------------------------------------------------

        if action in ["upload_excel", "push_data_hr"] and not is_privileged:
            flash(
                "Access Denied: Your account role does not have permission to modify data records.",
                "danger"
            )

            log_to_database(
                session["user"],
                "UNAUTHORIZED_ACTION",
                f"Normal user attempted restricted action: {action}"
            )

            return redirect(url_for("dashboard"))

        if action in ["push_data_admin"] and not is_push_privileged:
            flash(
                "Access Denied: Your account role does not have permission to modify data records.",
                "danger"
            )

            log_to_database(
                session["user"],
                "UNAUTHORIZED_ACTION",
                f"Normal user attempted restricted action: {action}"
            )

            return redirect(url_for("dashboard"))

        # ------------------------------------------------------
        # CLEAR FILTERS
        # ------------------------------------------------------

        if action == "clear":
            log_to_database(
                session["user"],
                "CLEAR_FILTERS",
                "Reset search dashboard parameters."
            )

            # Redirecting to GET resets the location selection.
            # An empty location selection means all locations.
            return redirect(url_for("dashboard"))

        # ------------------------------------------------------
        # UPLOAD EXCEL
        # ------------------------------------------------------

        elif action == "upload_excel":
            uploaded_file = request.files.get("excel_file")

            if uploaded_file and uploaded_file.filename:
                temp_path = os.path.join(
                    app.root_path,
                    uploaded_file.filename
                )

                uploaded_file.save(temp_path)

                try:
                    records_added = upload_excel.excel_to_db(
                        temp_path
                    )

                    log_to_database(
                        session["user"],
                        "UPLOAD_EXCEL",
                        f"Uploaded manual entry file: {uploaded_file.filename} with {records_added} entries"
                    )

                    flash(
                        f"Upload complete! {records_added} new entries were added from {uploaded_file.filename}.",
                        "success"
                    )

                except Exception as e:
                    flash(
                        f"Upload failed: {str(e)}",
                        "danger"
                    )

                finally:
                    if os.path.exists(temp_path):
                        os.remove(temp_path)

            else:
                flash(
                    "No file selected.",
                    "danger"
                )

            return redirect(url_for("dashboard"))

        # ------------------------------------------------------
        # PUSH DATA TO HR
        # ------------------------------------------------------

        elif action == "push_data_hr":
            try:
                records_added = push_data_hr.write_to_transaction()

                if records_added is not None and records_added > 0:
                    log_to_database(
                        session["user"],
                        "PUSH_DATA",
                        f"Pushed {records_added} manual entries to transaction_log."
                    )

                    flash(
                        f"Push complete! {records_added} new unique entries were safely added to the transaction log.",
                        "success"
                    )

                else:
                    flash(
                        "Push complete. No new unique manual entries were found.",
                        "success"
                    )

            except Exception as e:
                flash(
                    f"Push Data Failed: {str(e)}",
                    "danger"
                )

            return redirect(url_for("dashboard"))

        # ------------------------------------------------------
        # PUSH DATA AS ADMIN
        # ------------------------------------------------------

        elif action == "push_data_admin":
            try:
                records_added = push_data_admin.write_to_transaction()

                if records_added is not None and records_added > 0:
                    log_to_database(
                        session["user"],
                        "PUSH_DATA",
                        f"Pushed {records_added} new data entries to transaction_log."
                    )

                    flash(
                        f"Push complete! {records_added} new unique entries were safely added to the transaction log.",
                        "success"
                    )

                else:
                    flash(
                        "Push complete. No new unique Manual, ZK, or HIK entries were found.",
                        "success"
                    )

            except Exception as e:
                flash(
                    f"Push Data Failed: {str(e)}",
                    "danger"
                )

            return redirect(url_for("dashboard"))

        # ------------------------------------------------------
        # 5. READ BADGE AND DATE FILTERS
        # ------------------------------------------------------

        selected_badge = request.form.get(
            "badge_id",
            "All"
        )

        start_date_str = request.form.get("start_date")
        end_date_str = request.form.get("end_date")

        # ------------------------------------------------------
        # 6. READ MULTIPLE LOCATION VALUES
        # ------------------------------------------------------

        # The HTML form must submit each selected location using:
        #
        # name="locations"
        #
        # For example, multiple checked checkboxes can all use
        # the same name="locations".
        #
        # request.form.getlist() retrieves all submitted values.

        submitted_locations = request.form.getlist("locations")

        # Backward compatibility:
        # If an older version of the HTML still submits a single
        # field named "location", accept that value too.

        if not submitted_locations:
            old_single_location = request.form.get("location")

            if old_single_location:
                submitted_locations = [old_single_location]

        # Build a lookup of valid database locations.
        # This prevents users from submitting arbitrary values.

        valid_location_lookup = {
            str(loc).strip().casefold(): str(loc).strip()
            for loc in location_list
            if loc is not None and str(loc).strip()
        }

        # If no location is submitted, or "All" is submitted,
        # do not apply a location restriction.

        submitted_all = (
            not submitted_locations
            or any(
                str(loc).strip().casefold() == "all"
                for loc in submitted_locations
                if loc is not None
            )
        )

        if submitted_all:
            selected_locations = []

        else:
            # Keep only valid locations.
            # Remove duplicates while preserving their order.

            selected_locations = []
            seen_locations = set()

            for submitted_location in submitted_locations:
                if submitted_location is None:
                    continue

                submitted_location = str(
                    submitted_location
                ).strip()

                if not submitted_location:
                    continue

                normalized_location = submitted_location.casefold()

                if normalized_location in valid_location_lookup:
                    canonical_location = valid_location_lookup[
                        normalized_location
                    ]

                    if normalized_location not in seen_locations:
                        selected_locations.append(
                            canonical_location
                        )

                        seen_locations.add(normalized_location)

            # If the submitted values contained no valid locations,
            # fall back to all locations instead of returning zero records.

            if not selected_locations:
                selected_locations = []

            # If every available location was selected, treat it as
            # "All locations". This also includes records whose IP
            # does not have a mapped location.

            elif (
                location_list
                and len(selected_locations) == len(valid_location_lookup)
            ):
                selected_locations = []

        # ------------------------------------------------------
        # 7. PRESERVE DATE VALUES
        # ------------------------------------------------------

        start_date_val = (
            start_date_str
            if start_date_str
            else start_date_val
        )

        end_date_val = (
            end_date_str
            if end_date_str
            else end_date_val
        )

        if not start_date_str or not end_date_str:
            flash(
                "Please select both a Start Date and an End Date."
            )

            return redirect(url_for("dashboard"))

        # ------------------------------------------------------
        # 8. PREPARE BADGE FILTER
        # ------------------------------------------------------

        badge_id = (
            None
            if selected_badge in ("All", "")
            else str(selected_badge).strip()
        )

        # ------------------------------------------------------
        # 9. VALIDATE DATES
        # ------------------------------------------------------

        try:
            start_date = datetime.strptime(
                start_date_str,
                "%m/%d/%Y"
            ).date()

            end_date = datetime.strptime(
                end_date_str,
                "%m/%d/%Y"
            ).date()

        except ValueError:
            flash("Invalid date format.")
            return redirect(url_for("dashboard"))

        if start_date > end_date:
            flash(
                "The end date must be after the start date."
            )

            return redirect(url_for("dashboard"))

        # ------------------------------------------------------
        # 10. FETCH ATTENDANCE USING ALL SELECTED FILTERS
        # ------------------------------------------------------

        try:
            raw_records = db.get_attendance(
                badge_id,
                start_date,
                end_date,
                locations=(
                    selected_locations
                    if selected_locations
                    else None
                )
            )

            if raw_records:

                # --------------------------------------------------
                # FORMAT RECORDS
                # --------------------------------------------------

                transactions = format_records(raw_records)


                daily_summary = create_daily_summary(
                    raw_records
                )

                time_inside_data = calculate_time_inside(
                    raw_records
                )

                summary = create_overall_summary(
                    raw_records
                )

                statistics_data = employee_statistics(
                    raw_records
                )

                warnings = detect_missing_pairs(
                    raw_records
                )

                anomalies = top_anomalies(
                    raw_records,
                    top_n=30
                )

                stats = statistics_data

                # --------------------------------------------------
                # ADD TOTAL TIME TO DAILY SUMMARY
                # --------------------------------------------------

                time_dict = {
                    (t['BadgeID'], t['Date']): t['TotalTimeInside']
                    for t in time_inside_data
                }

                for d in daily_summary:
                    d['TotalTime'] = time_dict.get(
                        (d['BadgeID'], d['Date']),
                        "00:00:00"
                    )

                # --------------------------------------------------
                # BUILD HOURLY CHART DATA
                # --------------------------------------------------

                chart_hours = (
                    [
                        str(i).zfill(2) + ":00"
                        for i in range(6, 24)
                    ]
                    + ["00:00"]
                )

                hour_counts_in = {
                    h: 0 for h in chart_hours
                }

                hour_counts_out = {
                    h: 0 for h in chart_hours
                }

                for r in raw_records:

                    dt = (
                        r.Datetime
                        if hasattr(r, 'Datetime')
                        else r[1]
                    )

                    status = (
                        r.InOut.upper().strip()
                        if hasattr(r, 'InOut')
                        else r[2].upper().strip()
                    )

                    if isinstance(dt, str):
                        try:
                            dt = datetime.strptime(
                                dt,
                                "%Y-%m-%d %H:%M:%S"
                            )
                        except ValueError:
                            continue

                    if isinstance(dt, datetime):
                        hr_str = dt.strftime("%H:00")

                        if hr_str in hour_counts_in:
                            if status == 'IN':
                                hour_counts_in[hr_str] += 1

                            elif status == 'OUT':
                                hour_counts_out[hr_str] += 1

                chart_labels = list(
                    hour_counts_in.keys()
                )

                chart_data_in = list(
                    hour_counts_in.values()
                )

                chart_data_out = list(
                    hour_counts_out.values()
                )

                # --------------------------------------------------
                # LOG SEARCH
                # --------------------------------------------------

                if action == "search":

                    location_description = (
                        ", ".join(selected_locations)
                        if selected_locations
                        else "All locations"
                    )

                    log_to_database(
                        session["user"],
                        "SEARCH",
                        (
                            f"Queried attendance for Badge: {selected_badge} "
                            f"between {start_date_str} and {end_date_str}. "
                            f"Locations: {location_description}"
                        )
                    )

            else:
                flash(
                    "No attendance records found for the selected criteria."
                )

        except Exception as e:
            flash(
                f"Data fetch error: {str(e)}"
            )

        # ------------------------------------------------------
        # 11. EXPORT TO EXCEL
        # ------------------------------------------------------

        if action == "export_excel":

            if not transactions:
                flash(
                    "Please perform a search first before exporting."
                )

            else:
                try:
                    filename = export_excel(
                        transactions,
                        daily_summary,
                        summary,
                        statistics_data,
                        warnings,
                        anomalies,
                        chart_labels,
                        chart_data_in,
                        chart_data_out,
                        location=(
                            selected_locations
                            if selected_locations
                            else None
                        )
                    )

                    log_to_database(
                        session["user"],
                        "EXPORT_EXCEL",
                        f"Exported dataset to Excel: {filename}"
                    )

                    return send_file(
                        filename,
                        as_attachment=True
                    )

                except Exception as e:
                    flash(
                        f"Excel Export Failed: {str(e)}"
                    )

        # ------------------------------------------------------
        # 12. EXPORT TO PDF
        # ------------------------------------------------------

        elif action == "export_pdf":

            if not transactions:
                flash(
                    "Please perform a search first before exporting."
                )

            else:
                try:
                    filename = export_pdf(
                        transactions,
                        daily_summary,
                        summary,
                        statistics_data,
                        warnings,
                        anomalies,
                        chart_labels,
                        chart_data_in,
                        chart_data_out,
                        location=(
                            selected_locations
                            if selected_locations
                            else None
                        )
                    )

                    log_to_database(
                        session["user"],
                        "EXPORT_PDF",
                        f"Exported dataset to PDF: {filename}"
                    )

                    return send_file(
                        filename,
                        as_attachment=True
                    )

                except Exception as e:
                    flash(
                        f"PDF Export Failed: {str(e)}"
                    )

    # ----------------------------------------------------------
    # 13. CHOOSE DASHBOARD TEMPLATE
    # ----------------------------------------------------------

    if is_push_privileged:
        template_to_render = "dashboard.html"

    elif is_privileged:
        template_to_render = "hr_dashboard.html"

    else:
        template_to_render = "normal_dashboard.html"

    # ----------------------------------------------------------
    # 14. RENDER DASHBOARD
    # ----------------------------------------------------------

    return render_template(
        template_to_render,

        username=session["user"],
        user_role=current_user_role,

        badges=badge_list,

        stats=stats,
        transactions=transactions,
        daily_summary=daily_summary,
        time_inside_data=time_inside_data,
        summary=summary,
        statistics_data=statistics_data,
        warnings=warnings,
        anomalies=anomalies,

        start_date=start_date_val,
        end_date=end_date_val,

        selected_badge=selected_badge,

        # All available locations from dbo.Machine.
        locations=location_list,

        # List of currently selected locations.
        # Empty list means all locations.
        selected_locations=selected_locations,

        # Retained for compatibility with older templates
        # that may still reference selected_location.
        selected_location=(
            selected_locations[0]
            if len(selected_locations) == 1
            else "All"
        ),

        chart_labels=chart_labels,
        chart_data_in=chart_data_in,
        chart_data_out=chart_data_out
    )


if __name__ == "__main__":
    app.run(
        host='0.0.0.0',
        port=5000,
        debug=True
    )