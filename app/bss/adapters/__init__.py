import logging
from abc import ABC, abstractmethod
from datetime import datetime
from typing import AsyncIterator, List, Dict, Optional, Callable, Iterator, Tuple

from pydantic import BaseModel

from app_config import AppConfig
from bss.adapters.otp import OTPHandler, SampleOTPHandler
from bss.adapters.session_management import SessionManagement
from bss.sessions import SessionInfo, configure_session_storage
from bss.types import (UserInfo, EndUser, ContactInfo, CDRInfo,
                       Capabilities,
                       UserCreateResponse,
                       CustomResponse, CustomRequest, UserVoicemailsResponse, UserVoicemailMessagePatch,
                       VoicemailMessageDetails,
                       CallQueue, UserCallQueuesResponse,
                       UserCallRefusalCausesResponse,
                       UserEventGroup,
                       UserEventType,
                       eval_as_bool)
from module_loader import ModuleLoader
from report_error import raise_webtrit_error


class AttrMap(BaseModel):
    """Define how to map the attributes of one data structure
    (e.g. how user data is stored in external system) to the
    naming used in WebTrit.

    For example, if the external system uses "login" attribute
    to store the customer's username, and WebTrit uses "user_id",
    then the mapping would be:
    AttrMap(new_key = "user_id", old_key = "login")

    If we need to do some conversion, e.g. strip off the "+" in
    front of a phone number, we can supply the function that will do
    the desired converion via converter parameter:
    AttrMap(new_key = "main", old_key = "phone_num",
        converter = lambda x: x[1:] if x.startswith("+") else x
    """
    new_key: str
    old_key: Optional[str] = None  # if not provided, the old name is used
    converter: Optional[Callable] = None  # custom conversion function


class CustomMethodCall(ABC):
    """A prototype for implemeting your own, custom methods in the adapter. 
    
    Do something specific to your app - could be validation of user
    data during signup; or getting a list of 'call-to-action' items
    such as promotions to show in the app; or anything else.        
    """

    def custom_method_public(self,
                             method_name: str,
                             data: CustomRequest,
                             headers: Optional[Dict] = {},
                             tenant_id: str = None,
                             lang: str = None) -> CustomResponse:
        """
        This method is unprotected and is called prior to authenticating the user
        - e.g. while signing up return the list of available packages a customer can pick.
        
        Parameters:
        method_name (str): the first param in the URL of the request (e.g. if your
            app calls /custom/offers/ - then it will be "offers")
        data (CustomRequest AKA Dict): extra info sent in the request body
            (e.g. you send there the data customer already entered such as his/her ZIP code)
        headers (Dict): HTTP headers of the request
        extra_path_params (str): any extra parameters in the URL (e.g. if your app calls
            /custom/offers/98275/ then it will containt "98275"
        tenant_id (str): the tenant ID (if provided) - to separate the processing
            in multi-tentant environment
        
        Returns:
        CustomResponse (Dict): the data to be returned to the app "as is"
        
        """
        pass

    def custom_method_private(self,
                              session: SessionInfo,
                              user_id: str,
                              method_name: str,
                              data: CustomRequest,
                              headers: Optional[Dict] = {},
                              tenant_id: str = None,
                              lang: str = None) -> CustomResponse:
        """Same thing as custom_method_public but is only allowed
        to be called when an app is already established an authenticated
        session on behalf of the user.
        
        The only diff with custom_method_public are extra parameters:

        - session (SessionInfo): full info about the established session 
        - user_id (str):   the user ID (e.g. email address) of the user

        note that we do NOT supply the full user info here to avoid doing
        a query to the external system to retrieve it. For most cases
        knowing it is an authenticated user "xyz" is enough.
        """
        pass


class AutoProvisionByToken(ABC):
    """Establish a new authenticated session based on a temporary token,
    provided via SMS/email/QR code/etc."""

    def autoprovision_session(self, config_token: str, tenant_id: str = None) -> SessionInfo:
        """Verify the token and if it is valid - return the info about a new session."""
        raise NotImplementedError("Override this method in your sub-class")


class InAppSignup(ABC):
    """Allow users to register from the app, passing the data via the WebTrit and adapter
    to the actual BSS system. If you decide to implement it, please think carefully
    about the security and anit-fraud measures you need to take to prevent abuse."""

    # since most adapters do not need to create&delete users or perform custom actions,
    # we do not make these abstract methos, so the developer
    # does not have to bother overriding them with empty methods
    def signup(self, user_data, tenant_id: str = None) -> UserCreateResponse:
        """Create a new user/customer as a part of the sign-up process"""
        raise NotImplementedError("Override this method in your sub-class")

    def delete_user(self, user: UserInfo):
        """Delete an existing user - this functionality is required by
        Google/Apple marketplace if the app allows to sign up"""
        raise NotImplementedError("Override this method in your sub-class")


class BSSAdapter(SessionManagement, OTPHandler,
                 CustomMethodCall, InAppSignup, AutoProvisionByToken):
    # names of config variables to turn on/off capabilities
    CONFIG_CAPABILITIES_OPTIONS = dict(
        SIGNUP=dict(default=False, option=Capabilities.signup),
        PASSWORD=dict(default=True, option=Capabilities.passwordSignin),
        OTP=dict(default=False, option=Capabilities.otpSignin),
        AUTO_PROVISION=dict(default=False, option=Capabilities.autoProvision),
        CDRS=dict(default=False, option=Capabilities.callHistory),
        RECORDINGS=dict(default=False, option=Capabilities.recordings),
        TRANSCRIPTION=dict(default=False, option=Capabilities.transcription),
        EXTENSIONS=dict(default=True, option=Capabilities.extensions),
        VOICEMAIL=dict(default=False, option=Capabilities.voicemail),
        CUSTOM_METHODS=dict(default=False, option=Capabilities.customMethods),
        INTERNAL_MESSAGING=dict(default=True, option=Capabilities.internal_messaging),
        SMS_MESSAGING=dict(default=False, option=Capabilities.sms_messaging),
        USER_EVENTS=dict(default=False, option=Capabilities.user_events),
        NOTIFICATIONS=dict(default=False, option=Capabilities.notifications),
        NOTIFICATIONS_PUSH=dict(default=False, option=Capabilities.notifications_push),
        DIRECT_PRESENCE=dict(default=True, option=Capabilities.direct_presence),
        SIP_PRESENCE=dict(default=True, option=Capabilities.sip_presence),
        SIP_DIALOGS=dict(default=True, option=Capabilities.sip_dialogs),
        SIP_MWI=dict(default=True, option=Capabilities.sip_mwi),
        CONFERENCE=dict(default=False, option=Capabilities.conference),
        CONVERSATION_MUTE=dict(default=True, option=Capabilities.conversation_mute),
        CALL_CENTER=dict(default=False, option=Capabilities.call_center),
        VOICEMAIL_SAVE=dict(default=True, option=Capabilities.voicemail_save),
        VOICEMAIL_TRASH=dict(default=True, option=Capabilities.voicemail_trash),
        VOICEMAIL_FORWARD=dict(default=True, option=Capabilities.voicemail_forward),
        SESSION_AUTO_TERMINATE=dict(default=True, option=Capabilities.session_auto_terminate),
        DIAL_COLLEAGUES_ON_EXTENSION=dict(default=False, option=Capabilities.dial_colleagues_on_extension),
        CALL_REFUSAL_CAUSES=dict(default=True, option=Capabilities.call_refusal_causes),
    )
    # Capabilities that only mean anything alongside another one. Advertising
    # `voicemailSave` on a deployment whose voicemail screen is switched off would
    # describe a control the client can never reach (WT-1878).
    CAPABILITY_DEPENDENCIES = {
        Capabilities.voicemail_save: Capabilities.voicemail,
        Capabilities.voicemail_trash: Capabilities.voicemail,
        Capabilities.voicemail_forward: Capabilities.voicemail,
        # How a forward is carried out, so only alongside the forward itself
        Capabilities.voicemail_forward_adaptee: Capabilities.voicemail_forward,
        # A transcript is a property of a call recording, and its id comes from the
        # same call history row - with recordings off there is nothing to ask about
        # (WT-1963).
        Capabilities.transcription: Capabilities.recordings,
        # The message waiting subscription only feeds the voicemail push and list
        # refresh; without a voicemail screen there is no box to watch (WT-2224).
        Capabilities.sip_mwi: Capabilities.voicemail,
    }
    # what our adapter can do in general (what is coded)
    # should be overridden in the sub-class
    CAPABILITIES = []

    def calculate_capabilities(self) -> List:
        """Calculate the adapter capabilities based on it's settings and config options"""

        # A copy: the loop below appends to and removes from this list, and doing that
        # to the class attribute leaked between calls. PortaSwitchAdapter calls this
        # twice - once in __init__, once in initialize() - so a capability the config
        # disabled was gone from the class list by the second call and could never be
        # switched back on.
        capabilities = list(self.CAPABILITIES)
        for option, data in self.CONFIG_CAPABILITIES_OPTIONS.items():
            capability_id = data['option']
            if capability_id in self.CAPABILITIES:
                # we support it in general - let's see if it is enabled in config
                if (cfg_val := self.config.get_conf_val("Capabilities",
                                                        option, default=None)) \
                        is not None:
                    # a value provided in the config
                    cfg_val = eval_as_bool(cfg_val)
                else:
                    # not defined in the config, use default
                    cfg_val = data.get('default', False)

                if cfg_val:
                    # include it
                    capabilities.append(capability_id)
                else:
                    # disabled - remove it
                    capabilities.remove(capability_id)

        enabled = set(capabilities)
        # Drop anything whose parent capability did not survive the config, until nothing
        # changes: a dependency can have one of its own (the adaptee forward needs the
        # forward, which needs voicemail), and one pass would keep the grandchild.
        while dropped := {
            capability for capability, required in self.CAPABILITY_DEPENDENCIES.items()
            if capability in enabled and required not in enabled
        }:
            enabled -= dropped
        return list(enabled)

    def __init__(self, config: AppConfig):
        self.config = config

    def initialize(self) -> bool:
        """Initialize some session-related data, e.g. open a connection
        to the database. This can be done after the creation of a new
        object."""
        self.capabilities = self.calculate_capabilities()

    async def shutdown(self) -> None:
        """Stop whatever the adapter runs in the background. Called once when the
        application shuts down, before its shared HTTP clients are closed, so that
        nothing is left mid-request on a closed client. Nothing to stop by default."""
        return None

    def call_events_secret(self) -> Optional[str]:
        """The key Core presents for the call events endpoints (WT-2352); None when this
        adapter has no call events, and the endpoints then answer 404."""
        return None

    async def call_events_company(self, user_id: str) -> str:
        """The key of the company whose call events cover `user_id`'s calls."""
        raise NotImplementedError("Override this method in your sub-class")

    async def open_call_events(self, company: str) -> AsyncIterator[dict]:
        """The company's call events: `subscribed` first, then `event` and `ping` lines."""
        raise NotImplementedError("Override this method in your sub-class")

    async def call_events_xdrs(self, company: str, call_ids: List[str], since: datetime) -> dict:
        """The billed legs of a customer call (`legs`), the company's hunt groups (`groups`) and whom
        they ring (`members`)."""
        raise NotImplementedError("Override this method in your sub-class")

    # virtual methods - override them in your subclass
    # these two are class methods, so they can be called without
    # creating an object instance
    @classmethod
    def name(cls) -> str:
        """The name of the adapter"""
        raise NotImplementedError("Override this method in your sub-class")

    @classmethod
    def version(cls) -> str:
        """The version"""
        raise NotImplementedError("Override this method in your sub-class")

    # these are regular class methods
    def get_capabilities(self) -> list:
        """Capabilities of your hosted PBX / BSS / your API adapter"""
        return self.capabilities

    @abstractmethod
    def authenticate(self, user: UserInfo, password: str = None) -> SessionInfo:
        """Authenticate user with username and password and obtain an API token for
        further requests."""
        raise NotImplementedError("Override this method in your sub-class")

    @abstractmethod
    def retrieve_user(self, session: SessionInfo, user: UserInfo) -> EndUser:
        """Obtain user's information - most importantly, his/her SIP credentials."""
        raise NotImplementedError("Override this method in your sub-class")

    def retrieve_voicemails(
        self,
        session: SessionInfo,
        user: UserInfo,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
    ) -> UserVoicemailsResponse:
        """Obtain user's voicemails, optionally filtered by delivery date range"""
        raise NotImplementedError("Override this method in your sub-class")

    def retrieve_voicemail_message_details(self, session: SessionInfo, user: UserInfo,
                                           message_id: str) -> VoicemailMessageDetails:
        """Obtain user's voicemail message details information"""
        raise NotImplementedError("Override this method in your sub-class")

    def retrieve_voicemail_message_attachment(
            self,
            session: SessionInfo,
            message_id: str,
            file_format: str,
    ) -> tuple[str, Iterator]:
        """Obtain the media file for a user's voicemail message"""
        raise NotImplementedError("Override this method in your sub-class")

    def patch_voicemail_message(self, session: SessionInfo, message_id: str,
                                body: UserVoicemailMessagePatch) -> UserVoicemailMessagePatch:
        """Update attributes for a user's voicemail message"""
        raise NotImplementedError("Override this method in your sub-class")

    def delete_voicemail_message(self, session: SessionInfo, message_id: str) -> None:
        """Delete an existing user's voicemail message"""
        raise NotImplementedError("Override this method in your sub-class")

    def forward_voicemail_message(self, session: SessionInfo, message_id: str, to_user_id: str) -> None:
        """Pass a voicemail message on into another user's mailbox, on the PBX itself
        (`voicemailForwardAdaptee`)"""
        raise NotImplementedError("Override this method in your sub-class")

    def retrieve_call_queues(self, session: SessionInfo, user: UserInfo) -> UserCallQueuesResponse:
        """Obtain the call queues the user is assigned to, with their live load."""
        raise NotImplementedError("Override this method in your sub-class")

    def set_call_queue_login(self, session: SessionInfo, user: UserInfo,
                             queue_id: str, logged_in: bool) -> CallQueue:
        """Log the user in to / out of a single call queue."""
        raise NotImplementedError("Override this method in your sub-class")

    def set_all_call_queues_login(self, session: SessionInfo, user: UserInfo,
                                  logged_in: bool) -> UserCallQueuesResponse:
        """Log the user in to / out of every call queue they are assigned to."""
        raise NotImplementedError("Override this method in your sub-class")

    def retrieve_call_refusal_causes(self, session: SessionInfo,
                                     user: UserInfo) -> UserCallRefusalCausesResponse:
        """Obtain which SIP response code stands for which reason of refusing the
        user's outgoing call."""
        raise NotImplementedError("Override this method in your sub-class")

    def create_user_event(
            self,
            user: UserInfo,
            timestamp: datetime,
            group: UserEventGroup,
            type: UserEventType,
            data: Optional[dict] = None,
    ) -> None:
        """Create user's event"""
        raise NotImplementedError("Override this method in your sub-class")

    @abstractmethod
    def retrieve_contacts(self, session: SessionInfo, user: UserInfo) -> List[ContactInfo]:
        """List of other extensions in the PBX"""
        raise NotImplementedError("Override this method in your sub-class")

    def retrieve_contacts_v2(
            self, session: SessionInfo,
            user: UserInfo,
            search: Optional[str] = None,
            phone_numbers: List[str] = [],
            page: Optional[int] = 1,
            items_per_page: Optional[int] = 100,
            sms_capable: bool = False,
    ) -> tuple[List[ContactInfo], int]:
        """List of other extensions in the PBX; with sms_capable, only those having an SMS number"""
        raise NotImplementedError("Override this method in your sub-class")

    def retrieve_contact_by_user_id(self, session: SessionInfo, user: UserInfo, user_id: str) -> ContactInfo:
        """Retrieve extension by User ID in the PBX"""
        raise NotImplementedError("Override this method in your sub-class")

    @abstractmethod
    def retrieve_calls(
            self,
            session: SessionInfo,
            user: UserInfo,
            page: Optional[int] = 1,
            items_per_page: Optional[int] = 100,
            time_from: Optional[datetime] = None,
            time_to: Optional[datetime] = None,
            time_floor: Optional[datetime] = None,
    ) -> Tuple[List[CDRInfo], int]:
        """Obtain CDRs (call history) of the user; none from before `time_floor`, which,
        unlike `time_from`, may only narrow whatever range the adapter defaults to"""
        raise NotImplementedError("Override this method in your sub-class")

    @abstractmethod
    def retrieve_call_recording(
            self, session: SessionInfo, recording_id: str
    ) -> tuple[str, Iterator]:
        """Get the media file for a previously recorded call."""
        raise NotImplementedError("Override this method in your sub-class")

    # Not abstract: an adapter that does not list the `transcription` capability can
    # never have this called, so there is nothing for it to override (WT-1963).
    def retrieve_call_transcription(
            self, session: SessionInfo, recording_id: str,
            format: Optional[str] = None, check_only: bool = False
    ):
        """Get the speech-to-text transcription of a previously recorded call."""
        raise NotImplementedError("Override this method in your sub-class")

    # Public recording links (WT-1993). Not abstract, and answering 501 rather than
    # raising NotImplementedError: an adapter with recordings but without links must
    # say so to the client instead of failing with a 500.
    def issue_recording_link(
            self, session: SessionInfo, recording_id: str, ttl: Optional[int] = None
    ) -> Tuple[str, bool]:
        """Get a link_id that opens the recording with no session, and whether the
        transcript is reachable through it too."""
        raise_webtrit_error(501, f"Public recording links are not supported by adapter {self.name()}")

    def retrieve_linked_call_recording(self, link_id: str) -> tuple[str, Iterator]:
        """Get the media file behind a public recording link."""
        raise_webtrit_error(501, f"Public recording links are not supported by adapter {self.name()}")

    def retrieve_linked_call_transcription(
            self, link_id: str, format: Optional[str] = None, check_only: bool = False
    ):
        """Get the transcription behind a public recording link."""
        raise_webtrit_error(501, f"Public recording links are not supported by adapter {self.name()}")

    @abstractmethod
    def signup(self, user_data, tenant_id: str = None) -> UserCreateResponse:
        """Create a new user as a part of the sign-up process"""
        raise NotImplementedError("Override this method in your sub-class")

    @classmethod
    def remap_dict(self, mapping: List[AttrMap], data: dict) -> dict:
        """Remap the keys of the dictionary"""
        new_dict = {}
        for x in mapping:
            value = data.get(x.old_key if x.old_key else x.new_key, None)
            new_dict[x.new_key] = value if not x.converter else x.converter(value)
        return new_dict

    @classmethod
    def compose_display_name(cls, first_name: str, last_name: str) -> str:
        """Compose the display name from the first and last name"""
        if first_name and last_name:
            return f"{last_name}, {first_name}"
        return first_name if first_name else last_name

    def default_id_if_none(self, tenant_id: str) -> str:
        """Provide a defaut value for tenant ID if none is supplied in HTTP headers"""
        return tenant_id if tenant_id else "default"


class BSSAdapterExternalDB(BSSAdapter, SampleOTPHandler):
    """Supply to WebTrit core information about
    VoIP users (only their SIP credentials) and the list of
    extensions (other users) in the PBX. This typically is
    required when the VoIP system or PBX does not have a proper
    API to retrive the information; so the user data is "replicated"
    into some other DB (e.g. MySQL, MongoDB, Firestore, etc.) so
    it can be retrieved by WebTrit."""

    def __init__(self, config: AppConfig, *args, **kwargs):
        super().__init__(config, *args, **kwargs)
        self.config = config
        self.sessions = configure_session_storage(config)

        # these have to be re-assigned in the sub-class constructor
        self.user_db = None
        self.otp_db = None

    def find_user_by_login(self, user: UserInfo):
        """The same users may use different login IDs, e.g.
        email, phone number or made-up login username.
        By default we assume login is the same as the user_id,
        but you can override this method in your sub-class to
        enable more creative search by various options. """
        # important: need to use user.login here, not user.user_id
        return self.user_db.get(user.login, None)

    def retrieve_user_info(self, user: UserInfo):
        """Get the full user data using user's unique ID - typically user.user_id"""
        return self.user_db.get(user.user_id, None)

    def extract_user_id(self, user_data: object) -> str:
        """Extract user_id (unique and unmutable identifier of the user)
        from the data in the DB. Please override it in your sub-class"""
        if hasattr(user_data, "user_id"):
            # we receive a proper dataclass object
            return user_data.user_id
        elif hasattr(user_data, "get"):
            return user_data.get("user_id", None)
        else:
            return None

    def verify_password(self, user_data, password: str) -> bool:
        """Verify that the supplied password is correct - please override it
        in your sub-class to perform a proper vertification using the structure
        of your data in the DB"""
        if hasattr(user_data, "password"):
            # we receive a proper dataclass object
            passw_in_db = user_data.password
        elif hasattr(user_data, "get"):
            passw_in_db = user_data.get("password", None)
        else:
            return False
        return passw_in_db == password

    def produce_user_object(self, db_data) -> EndUser:
        """Create a user object from the data in the DB"""
        return EndUser(**db_data)

    def authenticate(self, user: UserInfo, password: str = None) -> SessionInfo:
        """Authenticate user with username and password and
        produce an API token for further requests."""

        user_data = self.find_user_by_login(user)
        if user_data:
            if self.verify_password(user_data, password):
                # everything is in order, create a session
                user.user_id = self.extract_user_id(user_data)
                session = self.sessions.create_session(user)
                self.sessions.store_session(session)
                return session

            raise_webtrit_error(401,
                                error_message="Password validation fails",
                                extra_error_code="incorrect_credentials")

        # something is wrong. your code should raise its own exception
        # with a more descriptive message to simplify the process of fixing the problem
        raise_webtrit_error(401, error_message="User authentication error")

    def retrieve_user(self, session: SessionInfo, user: UserInfo) -> EndUser:
        """Obtain user's information - most importantly, his/her SIP credentials."""

        user_data = self.retrieve_user_info(user)
        if user_data:
            return self.produce_user_object(user_data)

        # no such session
        raise_webtrit_error(404, error_message="User not found")

    # these are the "standard" methods from BSSAdapter you are expected to override
    @classmethod
    def version(cls) -> str:
        """The version"""
        raise NotImplementedError("Override this method in your sub-class")

    @classmethod
    def name(cls) -> str:
        """The name of the adapter"""
        raise NotImplementedError("Override this method in your sub-class")

    @abstractmethod
    def retrieve_contacts(self, session: SessionInfo, user: UserInfo) -> List[ContactInfo]:
        """List of other extensions in the PBX"""
        raise NotImplementedError("Override this method in your sub-class")

    def retrieve_contacts_v2(
            self, session: SessionInfo,
            user: UserInfo,
            search: Optional[str] = None,
            phone_numbers: List[str] = [],
            page: Optional[int] = 1,
            items_per_page: Optional[int] = 100,
            sms_capable: bool = False,
    ) -> tuple[List[ContactInfo], int]:
        """List of other extensions in the PBX; with sms_capable, only those having an SMS number"""
        raise NotImplementedError("Override this method in your sub-class")

    @abstractmethod
    def retrieve_calls(
            self,
            session: SessionInfo,
            user: UserInfo,
            page: Optional[int] = 1,
            items_per_page: Optional[int] = 100,
            time_from: Optional[datetime] = None,
            time_to: Optional[datetime] = None,
            time_floor: Optional[datetime] = None,
    ) -> Tuple[List[CDRInfo], int]:
        """Obtain CDRs (call history) of the user; none from before `time_floor`, which,
        unlike `time_from`, may only narrow whatever range the adapter defaults to"""
        raise NotImplementedError("Override this method in your sub-class")

    @abstractmethod
    def retrieve_call_recording(
            self, session: SessionInfo, recording_id: str
    ) -> tuple[str, Iterator]:
        """Get the media file for a previously recorded call."""
        raise NotImplementedError("Override this method in your sub-class")

    def signup(self, user_data, tenant_id: str = None) -> UserCreateResponse:
        """Create a new user / customer as a part of the sign-up process"""
        raise NotImplementedError("Override this method in your sub-class")

    def create_new_user(self, user_data, tenant_id: str = None) -> UserCreateResponse:
        """Deprecated version"""
        raise NotImplementedError("This method has been renamed to 'signup', update your code")


# initialize BSS Adapter
def initialize_bss_adapter(root_package: str, config: AppConfig) -> BSSAdapter:
    """Create an instance of BSS adapter - of the type specified in the config"""

    bss_module_path = config.get_conf_val("BSS", "Adapter", "Path")
    bss_module_name = config.get_conf_val(
        "BSS", "Adapter", "Module", default="bss.adapters.example"
    )
    bss_class_name = config.get_conf_val(
        "BSS", "Adapter", "Class", default="ExampleBSSAdapter"
    )
    class_ref = ModuleLoader.load_module_and_class(
        bss_module_path, bss_module_name, bss_class_name, root_package
    )
    adapter = class_ref(config=config)
    adapter.initialize()
    logging.info(f"Initialized BSS adapter: {bss_class_name} v{adapter.version()}")
    return adapter
