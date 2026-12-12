import hashlib
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import ClassVar

import arrow
from pyramid.httpexceptions import HTTPSeeOther
from pyramid.response import Response
from sqlalchemy.orm.attributes import flag_modified

from weasyl import (
    define,
    emailer,
    login,
    moderation,
    profile,
    resetpassword,
    turnstile,
    two_factor_auth,
)
from weasyl.controllers.decorators import (
    disallow_api,
    guest_required,
    login_required,
    token_checked,
)
from weasyl.define import LoginForm, DEFAULT_LOGIN_FORM
from weasyl.error import WeasylError
from weasyl.forms import PatternValidatingParser
from weasyl.sessions import create_session


logger = logging.getLogger(__name__)


# Session management functions

_parse_bypass_key = PatternValidatingParser(re.compile("[0-9a-z]{24}"))


@guest_required
def signin_get_(request):
    # TODO: `copy.replace` in Python 3.13
    form = DEFAULT_LOGIN_FORM.__replace__(
        allow_unsafe_password=_parse_bypass_key(request.GET.get("allow-unsafe-password", "")),
    )

    return Response(define.webpage(request.userid, "etc/signin.html", (None, "", form), title="Sign In", canonical_url="/signin"))


@dataclass(frozen=True, slots=True)
class InvalidCredentialsError:
    message: str
    hints: Iterable[str]

    is_leaked_credentials: ClassVar[bool] = False


class _LeakedCredentialsError:
    __slots__ = ()
    is_leaked_credentials = True


_LEAKED_CREDENTIALS_ERROR = _LeakedCredentialsError()


@guest_required
@token_checked
def signin_post_(request):
    credentials_leaked = False
    ecc = request.headers.get("Exposed-Credential-Check")
    if ecc:
        if len(ecc) == 1 and "1" <= ecc <= "4":
            credentials_leaked = ecc != "2"  # 2: just username "leaked" (Cloudflare Enterprise plan only, should never be set anyway)
        else:
            logger.warning("Ignoring unsupported Exposed-Credential-Check value on login attempt: %r", ecc)

    form = LoginForm(
        username=request.POST.get("username", ""),
        sfw=request.POST.get("sfwmode") == "sfw",
        allow_unsafe_password=_parse_bypass_key(request.POST.get("allow-unsafe-password", "")),
    )
    password = request.POST.get("password", "")
    referer = request.POST.get("referer") or "/"

    auth_result = login.authenticate_bcrypt(
        username=form.username,
        password=password,
    )

    if not isinstance(auth_result, login.InvalidCredentials) and credentials_leaked:
        bypass_success = False
        error = _LEAKED_CREDENTIALS_ERROR

        if form.allow_unsafe_password is not None:
            bypass_key_hash = hashlib.sha256(form.allow_unsafe_password.encode()).digest()
            result = define.engine.execute(
                "UPDATE ecc_auth_permits SET used = now()"
                " WHERE (userid, key_sha256) = (%(userid)s, %(key_sha256)s)"
                " AND used IS NULL",
                userid=auth_result.userid,
                key_sha256=bypass_key_hash,
            )
            if result.rowcount == 1:
                bypass_success = True
            else:
                already_used = define.engine.scalar(
                    "SELECT EXISTS (SELECT FROM ecc_auth_permits WHERE (userid, key_sha256) = (%(userid)s, %(key_sha256)s))",
                    userid=auth_result.userid,
                    key_sha256=bypass_key_hash,
                )
                error = InvalidCredentialsError(
                    message=(
                        "Leaked password bypass links are single-use, and this one has already been used. Please contact support." if already_used
                        else "Leaked password bypass link not valid."
                    ),
                    hints=(),
                )

        if not bypass_success:
            logger.warning("Rejecting login attempt with correct leaked credentials for user %d", auth_result.userid)
            return Response(define.webpage(request.userid, "etc/signin.html", (error, referer, form)))

        logger.warning("Accepting login attempt with correct leaked credentials for user %d", auth_result.userid)

    match auth_result:
        case login.Success(logid):
            login.signin(request, logid, ip_address=request.client_addr, user_agent=request.user_agent)

            response = HTTPSeeOther(location=define.path_redirect(referer))
            response.set_cookie('WZL', request.weasyl_session.sessionid, max_age=60 * 60 * 24 * 365,
                                secure=request.scheme == 'https', httponly=True)
            if form.sfw:
                response.set_cookie("sfwmode", "sfw", max_age=31536000)
            return response

        case login.SecondFactorRequired(logid):
            # Password authentication passed, but user has 2FA set, so verify second factor
            # Check if out of recovery codes; this should *never* execute normally, save for crafted
            #   webtests. However, check for it and log an error to Sentry if it happens.
            remaining_recovery_codes = two_factor_auth.get_number_of_recovery_codes(logid)
            if remaining_recovery_codes == 0:
                raise RuntimeError(f"Two-factor Authentication: Count of recovery codes for userid {logid} was zero upon password authentication succeeding, which should be impossible.")

            with define.sessionmaker_future.begin() as tx:
                sess = request.weasyl_session = create_session(None)
                sess.additional_data = {
                    # The timestamp at which password authentication succeeded
                    '2fa_pwd_auth_timestamp': arrow.utcnow().int_timestamp,
                    # The userid of the user attempting authentication
                    '2fa_pwd_auth_userid': logid,
                    # The number of times the user has attempted to authenticate via 2FA
                    '2fa_pwd_auth_attempts': 0,
                }
                tx.add(sess)

            response = Response(define.webpage(
                request.userid,
                "etc/signin_2fa_auth.html",
                [define.get_display_name(logid), referer, remaining_recovery_codes, None],
                title="Sign In - 2FA"
            ))
            response.set_cookie('WZL', sess.sessionid, max_age=60 * 60 * 24 * 365,
                                secure=request.scheme == 'https', httponly=True)
            if form.sfw:
                response.set_cookie("sfwmode", "sfw", max_age=31536000)
            return response

        case login.InvalidCredentials():
            hints = []

            if auth_result.inactive_username_exists:
                hints.append("If you changed your username, make sure to use the new one.")

            error = InvalidCredentialsError(
                message=(
                    "Incorrect username or password." if auth_result.username_exists
                    else "There’s no account with that username."
                ),
                hints=hints,
            )

            return Response(define.webpage(request.userid, "etc/signin.html", (error, referer, form)))

        case login.Banned(logid):
            message = moderation.get_ban_message(logid)
            return Response(define.errorpage(request.userid, message))

        case login.Suspended(logid):
            message = moderation.get_suspension_message(logid)
            return Response(define.errorpage(request.userid, message))

    raise WeasylError("Unexpected")  # pragma: no cover


@guest_required
def signin_2fa_auth_get_(request):
    sess = request.weasyl_session

    # Only render page if the session exists //and// the password has
    # been authenticated (we have a UserID stored in the session)
    if sess is None or not sess.additional_data or '2fa_pwd_auth_userid' not in sess.additional_data:
        raise WeasylError('InsufficientPermissions')
    tfa_userid = sess.additional_data['2fa_pwd_auth_userid']

    # Maximum secondary authentication time: 5 minutes
    session_life = arrow.utcnow().int_timestamp - sess.additional_data['2fa_pwd_auth_timestamp']
    if session_life > 300:
        login.signout(request)
        raise WeasylError('TwoFactorAuthenticationAuthenticationTimeout')
    else:
        ref = "/"
        return Response(define.webpage(
            request.userid,
            "etc/signin_2fa_auth.html",
            [define.get_display_name(tfa_userid), ref, two_factor_auth.get_number_of_recovery_codes(tfa_userid),
             None], title="Sign In - 2FA"))


@guest_required
@token_checked
def signin_2fa_auth_post_(request):
    sess = request.weasyl_session

    # Only render page if the session exists //and// the password has
    # been authenticated (we have a UserID stored in the session)
    if sess is None or not sess.additional_data or '2fa_pwd_auth_userid' not in sess.additional_data:
        raise WeasylError('InsufficientPermissions')
    tfa_userid = sess.additional_data['2fa_pwd_auth_userid']

    session_life = arrow.utcnow().int_timestamp - sess.additional_data['2fa_pwd_auth_timestamp']
    if session_life > 300:
        # Maximum secondary authentication time: 5 minutes
        login.signout(request)
        raise WeasylError('TwoFactorAuthenticationAuthenticationTimeout')
    elif two_factor_auth.verify(tfa_userid, request.params["tfaresponse"]):
        # 2FA passed, so login and cleanup.
        login.signout(request)
        login.signin(request, tfa_userid, ip_address=request.client_addr, user_agent=request.user_agent)
        # User is out of recovery codes, so force-deactivate 2FA
        if two_factor_auth.get_number_of_recovery_codes(tfa_userid) == 0:
            two_factor_auth.force_deactivate(tfa_userid)
            raise WeasylError('TwoFactorAuthenticationZeroRecoveryCodesRemaining',
                              links=[["2FA Dashboard", "/control/2fa/status"]])
        # Return to the target page.
        ref = request.POST["referer"] or "/"
        response = HTTPSeeOther(location=define.path_redirect(ref))
        response.set_cookie('WZL', request.weasyl_session.sessionid, max_age=60 * 60 * 24 * 365,
                            secure=request.scheme == 'https', httponly=True)
        return response
    elif sess.additional_data['2fa_pwd_auth_attempts'] >= 5:
        # Hinder brute-forcing the 2FA token or recovery code by enforcing an upper-bound on 2FA auth attempts.
        login.signout(request)
        raise WeasylError('TwoFactorAuthenticationAuthenticationAttemptsExceeded',
                          links=[["Sign In", "/signin"]])
    else:
        # Log the failed authentication attempt to the session and save
        with define.sessionmaker_future.begin() as tx:
            sess.additional_data['2fa_pwd_auth_attempts'] += 1
            flag_modified(sess, 'additional_data')
            tx.add(sess)
        # 2FA failed; respond with 2FA input page & inform user that authentication failed.
        return Response(define.webpage(
            request.userid,
            "etc/signin_2fa_auth.html",
            [define.get_display_name(tfa_userid), request.POST["referer"], two_factor_auth.get_number_of_recovery_codes(tfa_userid),
             "2fa"], title="Sign In - 2FA"))


@token_checked
@disallow_api
def signout_(request):
    if request.userid != 0:
        login.signout(request)

    response = HTTPSeeOther(location="/")
    response.delete_cookie('WZL')
    response.delete_cookie('sfwmode')
    return response


@guest_required
def signup_get_(request):
    return Response(define.webpage(request.userid, "etc/signup.html", (), options=("signup",), title="Create a Weasyl Account"))


@guest_required
@token_checked
def signup_post_(request):
    turnstile.require(request)

    form = request.web_input(
        username="", password="", email="")

    login.create(form)
    return Response(define.errorpage(
        request.userid,
        "**Success!** Your username has been reserved and a message "
        "has been sent to the email address you provided with "
        "information on how to complete the registration process. You "
        "should receive this email within the next hour.",
    ))


@guest_required
def verify_account_(request):
    login.verify(token=request.web_input(token="").token, ip_address=request.client_addr)
    return Response(define.errorpage(
        request.userid,
        "**Success!** Your email address has been verified "
        "and you may now sign in to your account.",
        [["Sign In", "/signin"]]))


@login_required
def verify_emailchange_get_(request):
    token = request.web_input(token="").token
    email = login.verify_email_change(request.userid, token)
    return Response(define.errorpage(
        request.userid,
        f"**Success!** Your email address was successfully updated to **{email}**.",
    ))


@guest_required
def forgotpassword_get_(request):
    return Response(define.webpage(request.userid, "etc/forgotpassword.html", title="Reset Forgotten Password"))


@guest_required
@token_checked
def forgetpassword_post_(request):
    turnstile.require(request)

    resetpassword.request(email=request.POST['email'])
    return Response(define.errorpage(
        request.userid,
        "**Success!** Information on how to reset your password has been sent to your email address.",
    ))


@guest_required
def resetpassword_get_(request):
    token = request.GET.get('token', "")
    reset_target = resetpassword.prepare(token=token)

    if reset_target is None:
        return Response(define.errorpage(
            request.userid,
            "This link does not appear to be valid. If you followed this link from your email, it may have expired."))

    if isinstance(reset_target, resetpassword.Unregistered):
        return Response(define.errorpage(
            request.userid,
            "The e-mail address **%s** is not associated with a Weasyl account." % (reset_target.email,),
            [["Sign Up", "/signup"]]))

    return Response(define.webpage(request.userid, "etc/resetpassword.html", [token, reset_target], options=("signup",), title="Reset Forgotten Password"))


@guest_required
@token_checked
def resetpassword_post_(request):
    expect_userid = int(request.POST['userid'])

    resetpassword.reset(
        token=request.POST['token'],
        password=request.POST['password'],
        expect_userid=expect_userid,
        address=request.client_addr,
    )

    # Invalidate user sessions for this user.
    profile.invalidate_other_sessions(expect_userid)

    return Response(define.errorpage(
        request.userid,
        "**Success!** Your password has been reset and you may now sign in to your account.",
        [["Sign In", "/signin"]]))


@login_required
@token_checked
def vouch_(request):
    if not define.is_vouched_for(request.userid):
        raise WeasylError("vouchRequired")

    targetid = int(request.POST['targetid'])

    updated = define.engine.execute(
        "UPDATE login SET voucher = %(voucher)s WHERE userid = %(target)s AND voucher IS NULL RETURNING email",
        voucher=request.userid,
        target=targetid,
    ).first()

    target_username = define.try_get_username(targetid)

    if updated is not None:
        define._get_all_config.invalidate(targetid)
        emailer.send(updated.email, "Weasyl Account Verified", define.render("email/verified.html", [target_username.sysname]))

    if target_username is None:
        assert updated is None
        raise WeasylError("Unexpected")

    raise HTTPSeeOther(location=request.route_path('profile_tilde', name=target_username.sysname))
